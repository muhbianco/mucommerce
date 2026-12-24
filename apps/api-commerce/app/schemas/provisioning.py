from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.core.config import settings
from app.provisioning.service import StoreUsage
from app.schemas.common import StrictModel
from app.tenancy.dns import instructions_for
from app.tenancy.models import DomainKind, DomainPurpose, DomainStatus, Tenant, TenantDomain

# The api-agents subscription key (`<service_code>:<user_id>`): theirs to shape, ours to store.
SubscriptionRef = Field(min_length=8, max_length=100, pattern=r"^[A-Za-z0-9_.:-]+$")


class StoreReserve(StrictModel):
    subscription_ref: str = SubscriptionRef
    account_id: str = Field(min_length=8, max_length=64)
    email: str = Field(min_length=3, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$")
    full_name: str = Field(min_length=1, max_length=160)
    slug: str = Field(min_length=3, max_length=63, pattern=r"^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$")
    name: str = Field(min_length=2, max_length=160)
    # The customer's own address (`loja.empresa.com.br` or `empresa.com.br`), chosen at purchase.
    # It comes in the reservation on purpose: a hostname already taken must answer 409 *before*
    # the wallet is debited.
    custom_domain: str | None = Field(default=None, min_length=4, max_length=253)


class StoreBillingState(StrictModel):
    state: Literal["active", "suspended"]
    # When the store stops serving. The catalog decides it (3 days after a failed renewal);
    # a suspension with no deadline takes the storefront down right away.
    grace_until: datetime | None = None
    reason: str | None = Field(default=None, max_length=120)


class StoreUsageRead(BaseModel):
    """What the store did since a date. Facts only: whether that is "used" is the catalog's call.

    The catalog owns the money, so it also owns the refund rule (api-agents
    `subscription_service`); this side just counts.
    """

    tenant_id: str
    status: str
    since: datetime
    # On the store at some point since then: still there, or archived after it. Archiving the
    # whole catalog right before asking for the money back does not make the store unused.
    products: int
    # Of those, the ones that were ever put up for sale.
    products_published: int
    # Orders placed since then, whatever became of them (cancelled ones included).
    orders: int

    @classmethod
    def of(cls, usage: StoreUsage) -> StoreUsageRead:
        return cls(
            tenant_id=usage.tenant_id,
            status=usage.status,
            since=usage.since,
            products=usage.products,
            products_published=usage.products_published,
            orders=usage.orders,
        )


class DomainState(BaseModel):
    hostname: str
    role: str
    status: str
    # Only for the customer's own domain: what they (or MuhBianco) must create in the DNS zone.
    txt_name: str | None = None
    txt_value: str | None = None
    cname_target: str | None = None
    a_records: list[str] = []
    apex: bool = False

    @classmethod
    def of(cls, domain: TenantDomain) -> DomainState:
        platform = domain.kind == DomainKind.PLATFORM_SUBDOMAIN
        dns = (
            None
            if platform
            else instructions_for(
                domain.hostname, domain.verification_token, domain.kind == DomainKind.CUSTOM_APEX
            )
        )
        return cls(
            hostname=domain.hostname,
            role=domain.role,
            status=domain.status,
            txt_name=dns.txt_name if dns else None,
            txt_value=dns.txt_value if dns else None,
            cname_target=dns.cname_target if dns else None,
            a_records=dns.a_records if dns else [],
            apex=bool(dns and dns.apex),
        )


class ChatwootEnable(StrictModel):
    # `chatwoot.empresa.com.br`; sem ele o cliente usa só <slug>.chatwoot.muhbianco.com.br.
    custom_domain: str | None = Field(default=None, min_length=4, max_length=253)


class ChatwootDomainsRead(BaseModel):
    tenant_id: str
    platform_host: str
    dashboard_url: str
    # O domínio do cliente, com os registros de DNS que faltam criar.
    custom_domain: DomainState | None
    # Todos os hosts ligados (ativos ou esperando DNS): a api-agents grava essa lista na
    # account do Chatwoot (`dashboard_hosts`), para o fork amarrar host → account.
    hosts: list[str]

    @classmethod
    def of(cls, tenant: Tenant) -> ChatwootDomainsRead:
        chat = [
            d
            for d in tenant.domains
            if d.purpose == DomainPurpose.CHATWOOT and d.status != DomainStatus.DISABLED
        ]
        platform_host = f"{tenant.slug}.{settings.chatwoot_base_domain}"
        custom = next((d for d in chat if d.kind != DomainKind.PLATFORM_SUBDOMAIN), None)
        return cls(
            tenant_id=tenant.id,
            platform_host=platform_host,
            dashboard_url=f"https://{platform_host}",
            custom_domain=DomainState.of(custom) if custom else None,
            hosts=sorted(d.hostname for d in chat),
        )


class StoreRead(BaseModel):
    tenant_id: str
    slug: str
    name: str
    status: str
    subscription_ref: str | None
    billing_grace_until: datetime | None
    storefront_url: str
    panel_url: str
    # The address the platform always gives the store. It answers as soon as `*.loja` resolves.
    platform_host: str
    # The customer's own domain, when they chose one, with the records still to be created.
    custom_domain: DomainState | None
    domains: list[DomainState]

    @classmethod
    def of(cls, tenant: Tenant) -> StoreRead:
        platform_host = f"{tenant.slug}.{settings.platform_base_domain}"
        storefront = [d for d in tenant.domains if d.purpose == DomainPurpose.STOREFRONT]
        custom = next(
            (d for d in storefront if d.kind != DomainKind.PLATFORM_SUBDOMAIN),
            None,
        )
        return cls(
            tenant_id=tenant.id,
            slug=tenant.slug,
            name=tenant.name,
            status=tenant.status,
            subscription_ref=tenant.subscription_ref,
            billing_grace_until=tenant.billing_grace_until,
            storefront_url=f"https://{platform_host}",
            panel_url=f"https://{settings.tenant_panel_host(tenant.slug)}",
            platform_host=platform_host,
            custom_domain=DomainState.of(custom) if custom else None,
            domains=[DomainState.of(d) for d in storefront],
        )
