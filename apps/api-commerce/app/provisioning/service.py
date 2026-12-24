"""A store bought in the MuhBianco catalog (api-agents), provisioned here.

The money and the store live in different services, so one purchase is three calls:

1. `reserve` — takes the slug and creates the store as `draft`, **before** the wallet is debited.
   A slug already taken answers 409 and nobody is charged.
2. `activate` — after the debit, the store goes `active`.
3. `release` — the debit failed, so the store is archived and its slug freed. The daily sweep
   does the same for a reservation the catalog never came back for (a crash between 1 and 2).

Every call is keyed by the subscription (api-agents `user_services.id`), so a retry adopts the
store the first attempt created instead of making a second one. Nothing here debits, prices or
renews anything: the catalog owns the money, this module owns the store.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.outbox import emit
from app.audit.writer import audit
from app.catalog.models import Product
from app.core.config import settings
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.core.hosts import InvalidHostnameError, normalize_hostname
from app.core.scopes import TenantRole
from app.identity.repository import AdminUserRepository
from app.identity.service import AdminAuthService
from app.models.base import utcnow
from app.orders.models import Order
from app.tenancy.context import CROSS_TENANT_OPTION
from app.tenancy.models import (
    DomainKind,
    DomainPurpose,
    DomainRole,
    DomainStatus,
    Tenant,
    TenantDomain,
    TenantStatus,
)
from app.tenancy.resolver import invalidate_host_cache
from app.tenancy.service import Actor, TenantService

# A reservation the catalog never activated is swept after this long (a crash between the slug
# reservation and the debit). Generous on purpose: sweeping a store someone paid for is worse
# than holding a slug for a day.
ORPHAN_RESERVATION_AGE = timedelta(hours=24)

ACTOR = Actor.system("provisioning")


@dataclass(frozen=True, slots=True)
class StoreUsage:
    tenant_id: str
    status: str
    since: datetime
    products: int
    products_published: int
    orders: int


class StoreProvisioningService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.tenants = TenantService(session)

    async def by_subscription(self, subscription_ref: str) -> Tenant | None:
        stmt = select(Tenant).where(Tenant.subscription_ref == subscription_ref)
        return (await self.session.execute(stmt)).scalars().first()

    async def usage(self, subscription_ref: str, *, since: datetime) -> StoreUsage:
        """Products and orders of this store since `since`. Read-only; counts, never rows."""
        tenant = await self._require(subscription_ref)
        start = since if since.tzinfo else since.replace(tzinfo=UTC)
        # No tenant is bound on this route (the caller speaks in subscriptions), so the filter
        # is written out in both queries.
        cross = {CROSS_TENANT_OPTION: True}
        products, published = (
            await self.session.execute(
                select(func.count(Product.id), func.count(Product.published_at))
                .where(Product.tenant_id == tenant.id)
                .where(or_(Product.archived_at.is_(None), Product.archived_at >= start))
                .execution_options(**cross)
            )
        ).one()
        orders = await self.session.scalar(
            select(func.count(Order.id))
            .where(Order.tenant_id == tenant.id, Order.created_at >= start)
            .execution_options(**cross)
        )
        return StoreUsage(
            tenant_id=tenant.id,
            status=tenant.status,
            since=start,
            products=int(products),
            products_published=int(published),
            orders=int(orders or 0),
        )

    async def reserve(
        self,
        *,
        subscription_ref: str,
        account_id: str,
        email: str,
        full_name: str,
        slug: str,
        name: str,
        custom_domain: str | None = None,
    ) -> Tenant:
        """Create the store as `draft` and make the buyer its owner. Idempotent.

        The customer's own domain is taken here, before the catalog debits anything: a hostname
        that belongs to someone else has to answer 409 while the purchase can still be abandoned.
        """
        existing = await self.by_subscription(subscription_ref)
        if existing is not None:
            await self._ensure_owner(existing, account_id, email, full_name)
            await self._ensure_custom_domain(existing, custom_domain)
            return existing

        tenant = await self.tenants.create(slug=slug, name=name, actor=ACTOR, plan="commerce")
        tenant.subscription_ref = subscription_ref
        await self.session.flush()
        await self._ensure_owner(tenant, account_id, email, full_name)
        await self._ensure_custom_domain(tenant, custom_domain)
        await emit(
            self.session,
            aggregate_type="tenant",
            aggregate_id=tenant.id,
            event_type="tenant.reserved",
            payload={"slug": tenant.slug, "subscription_ref": subscription_ref},
            tenant_id=tenant.id,
        )
        # The caller serialises the hosts right away, and Pydantic cannot await a lazy load.
        await self.session.refresh(tenant, ["domains"])
        return tenant

    async def activate(self, subscription_ref: str) -> Tenant:
        """The debit went through: the store goes live. Idempotent."""
        tenant = await self._require(subscription_ref)
        tenant.billing_grace_until = None
        if tenant.status == TenantStatus.ACTIVE:
            return tenant
        if tenant.status not in {TenantStatus.DRAFT, TenantStatus.SUSPENDED}:
            raise ConflictError("Loja não pode ser ativada nesta situação.", status=tenant.status)
        await self.tenants.set_status(tenant, TenantStatus.ACTIVE, ACTOR, reason="subscription")
        if tenant.activated_at is None:
            tenant.activated_at = utcnow()
        await self.session.flush()
        return tenant

    async def release(self, subscription_ref: str) -> Tenant | None:
        """The purchase fell through: archive the store and free the slug for whoever wants it."""
        tenant = await self.by_subscription(subscription_ref)
        if tenant is None:
            return None
        if tenant.status != TenantStatus.DRAFT:
            raise ConflictError("Só uma reserva ainda não ativada pode ser liberada.")
        return await self._archive_reservation(tenant)

    async def set_billing_state(
        self,
        *,
        subscription_ref: str,
        state: str,
        grace_until: datetime | None = None,
        reason: str | None = None,
    ) -> Tenant:
        """`suspended` (with the catalog's grace deadline) or `active` again after a top-up."""
        if state not in {"active", "suspended"}:
            raise ValidationError("Estado de cobrança inválido.", state=state)
        tenant = await self._require(subscription_ref)
        if state == "active":
            return await self.activate(subscription_ref)
        if tenant.status == TenantStatus.DRAFT:
            # Never activated: nothing is being served, so there is nothing to suspend.
            return tenant
        tenant.billing_grace_until = grace_until
        if tenant.status != TenantStatus.SUSPENDED:
            await self.tenants.set_status(
                tenant, TenantStatus.SUSPENDED, ACTOR, reason=reason or "billing"
            )
        await self.session.flush()
        await invalidate_host_cache([d.hostname for d in tenant.domains])
        return tenant

    async def sweep_orphan_reservations(self, *, now: datetime | None = None) -> list[str]:
        """Reservations the catalog never activated (its crash, our held slug)."""
        cutoff = (now or utcnow()) - ORPHAN_RESERVATION_AGE
        stmt = (
            select(Tenant)
            .where(Tenant.status == TenantStatus.DRAFT)
            .where(Tenant.subscription_ref.is_not(None))
            .where(Tenant.created_at < cutoff)
            .limit(100)
        )
        released: list[str] = []
        for tenant in (await self.session.execute(stmt)).scalars().all():
            await self._archive_reservation(tenant)
            released.append(tenant.id)
        return released

    # ------------------------------------------------------------------ chatwoot (ADR 0013)
    async def enable_chatwoot(self, subscription_ref: str, custom_domain: str | None) -> Tenant:
        """Endereços do painel do Chatwoot do cliente. Idempotente.

        `<slug>.chatwoot.muhbianco.com.br` entra ativo na hora (DNS curinga nosso); o domínio
        do cliente entra pelo fluxo de sempre (TXT + CNAME, verificação pelo job) e só vira
        router no Traefik quando estiver ativo. Trocar de domínio desliga o anterior.
        """
        tenant = await self._require(subscription_ref)
        if tenant.status not in {TenantStatus.ACTIVE, TenantStatus.SUSPENDED}:
            raise ConflictError("A loja precisa estar no ar para ligar o Chatwoot.")
        repo = self.tenants.repo

        platform_host = f"{tenant.slug}.{settings.chatwoot_base_domain}"
        platform = await repo.get_domain_by_hostname(platform_host)
        if platform is None:
            self.session.add(
                TenantDomain(
                    tenant_id=tenant.id,
                    hostname=platform_host,
                    kind=DomainKind.PLATFORM_SUBDOMAIN,
                    purpose=DomainPurpose.CHATWOOT,
                    role=DomainRole.PRIMARY,
                    status=DomainStatus.ACTIVE,
                    verified_at=utcnow(),
                )
            )
        elif platform.tenant_id != tenant.id:
            raise ConflictError("Endereço do Chatwoot já é de outra loja.", hostname=platform_host)
        else:
            platform.status = DomainStatus.ACTIVE

        wanted = None
        if custom_domain:
            try:
                wanted = normalize_hostname(custom_domain)
            except InvalidHostnameError as exc:
                raise ValidationError(str(exc), hostname=custom_domain) from exc
        for domain in await self._chatwoot_domains(tenant):
            if domain.kind != DomainKind.PLATFORM_SUBDOMAIN and domain.hostname != wanted:
                domain.status = DomainStatus.DISABLED
        if wanted:
            taken = await repo.get_domain_by_hostname(wanted)
            if taken is not None and taken.tenant_id == tenant.id:
                if taken.purpose != DomainPurpose.CHATWOOT:
                    raise ConflictError("Esse domínio já é o endereço da loja.", hostname=wanted)
                if taken.status == DomainStatus.DISABLED:
                    # Volta a verificar: o TXT já provado vale, o job reativa quando o CNAME bater.
                    taken.status = DomainStatus.PENDING_DNS
            else:
                await self.tenants.register_domain(
                    tenant,
                    hostname=wanted,
                    purpose=DomainPurpose.CHATWOOT,
                    role=DomainRole.ALIAS,
                    actor=ACTOR,
                )
        await self.session.flush()
        await self.session.refresh(tenant, ["domains"])
        await self._set_chatwoot_module(tenant, enabled=True)
        return tenant

    async def disable_chatwoot(self, subscription_ref: str) -> Tenant:
        """Add-on cancelado: os hosts saem do Traefik, mas continuam reservados à loja."""
        tenant = await self._require(subscription_ref)
        for domain in await self._chatwoot_domains(tenant):
            domain.status = DomainStatus.DISABLED
        await self.session.flush()
        await self.session.refresh(tenant, ["domains"])
        await self._set_chatwoot_module(tenant, enabled=False)
        return tenant

    async def _set_chatwoot_module(self, tenant: Tenant, *, enabled: bool) -> None:
        """O módulo `chatwoot` é da assinatura (ADR 0019): segue a compra, não o admin.

        Só escreve quando muda — as rotas são idempotentes e o api-agents repete a chamada.
        """
        atual = await self.tenants.repo.feature_flags(tenant.id)
        if atual.get("chatwoot", False) != enabled:
            await self.tenants.set_features(tenant, {"chatwoot": enabled}, ACTOR)

    async def _chatwoot_domains(self, tenant: Tenant) -> list[TenantDomain]:
        stmt = select(TenantDomain).where(
            TenantDomain.tenant_id == tenant.id, TenantDomain.purpose == DomainPurpose.CHATWOOT
        )
        return list((await self.session.execute(stmt)).scalars().all())

    # ------------------------------------------------------------------ internals
    async def _require(self, subscription_ref: str) -> Tenant:
        tenant = await self.by_subscription(subscription_ref)
        if tenant is None:
            raise NotFoundError("Nenhuma loja para esta assinatura.")
        return tenant

    async def _ensure_owner(
        self, tenant: Tenant, account_id: str, email: str, full_name: str
    ) -> None:
        auth = AdminAuthService(self.session)
        owner = await auth.ensure_account_user(
            account_id=account_id, email=email, full_name=full_name
        )
        repo = AdminUserRepository(self.session)
        membership = await repo.any_membership(owner.id, tenant.id)
        if membership is None:
            await auth.add_membership(
                user=owner, tenant_id=tenant.id, role=TenantRole.OWNER, actor=ACTOR.id
            )
        else:
            membership.role = TenantRole.OWNER
            membership.status = "active"
        await self.session.flush()

    async def _ensure_custom_domain(self, tenant: Tenant, hostname: str | None) -> None:
        """Register the buyer's own domain as an alias. Idempotent; 409 if it is someone else's."""
        if not hostname:
            return
        wanted = hostname.strip().lower().rstrip(".")
        # Looked up by hostname instead of walking `tenant.domains`: a store just created has
        # that collection unloaded, and an implicit lazy load inside async code blows up.
        taken = await self.tenants.repo.get_domain_by_hostname(wanted)
        if taken is not None and taken.tenant_id == tenant.id:
            return  # same purchase, retried
        await self.tenants.register_domain(
            tenant,
            hostname=wanted,
            purpose=DomainPurpose.STOREFRONT,
            role=DomainRole.ALIAS,
            actor=ACTOR,
        )
        await self.session.refresh(tenant, ["domains"])

    async def _archive_reservation(self, tenant: Tenant) -> Tenant:
        """Archive and rename: the slug and the hostname go back to the pool."""
        hosts = [domain.hostname for domain in tenant.domains]
        freed_slug = tenant.slug
        parked = f"{tenant.slug[:40]}-x{tenant.id[-8:]}"
        subscription_ref = tenant.subscription_ref
        for domain in list(tenant.domains):
            if domain.kind == DomainKind.PLATFORM_SUBDOMAIN:
                domain.hostname = _parked_host(domain.hostname, freed_slug, parked)
            else:
                # The buyer's own domain never pointed here (the purchase died first): drop the
                # row so the hostname is free for the retry, or for whoever else wants it.
                await self.session.delete(domain)
        tenant.slug = parked
        tenant.subscription_ref = None
        await self.session.flush()
        await self.session.refresh(tenant, ["domains"])
        await self.tenants.set_status(tenant, TenantStatus.ARCHIVED, ACTOR, reason="released")
        await audit(
            self.session,
            actor=ACTOR.id,
            action="tenant.reservation_released",
            entity_type="tenant",
            entity_id=tenant.id,
            tenant_id=tenant.id,
            before={"slug": freed_slug, "subscription_ref": subscription_ref},
            after={"slug": parked},
        )
        await invalidate_host_cache(hosts)
        return tenant


def _parked_host(hostname: str, slug: str, parked: str) -> str:
    head, _, rest = hostname.partition(".")
    return f"{parked}.{rest}" if head == slug and rest else f"{parked}-{hostname}"
