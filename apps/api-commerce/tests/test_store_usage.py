"""What the catalog reads before giving money back for a store: products and orders, per period."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.catalog.models import Product
from app.models.base import utcnow
from app.orders.models import Order
from app.tenancy.context import CROSS_TENANT_OPTION
from app.tenancy.models import Tenant
from tests.test_checkout_place import shop  # noqa: F401
from tests.test_customer_orders import placed_order
from tests.test_store_provisioning import AGENTS, BASE, purchase

REF = "commerce_store:conta-da-loja"


async def _usage(client: AsyncClient, ref: str, since: datetime) -> dict[str, Any]:
    response = await client.get(
        f"{BASE}/{ref}/usage", params={"since": since.isoformat()}, headers=AGENTS
    )
    assert response.status_code == 200, response.text
    return dict(response.json())


async def _write(session_factory: async_sessionmaker[AsyncSession], stmt: Any) -> None:
    async with session_factory() as session:
        await session.execute(
            stmt.execution_options(synchronize_session=False, **{CROSS_TENANT_OPTION: True})
        )
        await session.commit()


async def _sold_store(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    shop: Any,  # noqa: F811
) -> str:
    """A store with one published product and one order, tied to a catalog subscription."""
    await placed_order(client, session_factory, shop)
    tenant_id = str(shop[0].id)
    await _write(
        session_factory, update(Tenant).where(Tenant.id == tenant_id).values(subscription_ref=REF)
    )
    return tenant_id


async def test_a_store_just_bought_has_done_nothing(client: AsyncClient) -> None:
    body = purchase()
    ref = body["subscription_ref"]
    await client.post(f"{BASE}/reserve", json=body, headers=AGENTS)
    await client.post(f"{BASE}/{ref}/activate", headers=AGENTS)
    usage = await _usage(client, ref, utcnow() - timedelta(days=30))
    assert (usage["products"], usage["products_published"], usage["orders"]) == (0, 0, 0)
    assert usage["status"] == "active"


async def test_products_and_orders_of_the_period_are_counted(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    shop: Any,  # noqa: F811
) -> None:
    await _sold_store(client, session_factory, shop)
    usage = await _usage(client, REF, utcnow() - timedelta(days=1))
    assert (usage["products"], usage["products_published"], usage["orders"]) == (1, 1, 1)

    # Another store never sees these numbers.
    other = purchase(slug="outra-loja")
    await client.post(f"{BASE}/reserve", json=other, headers=AGENTS)
    empty = await _usage(client, other["subscription_ref"], utcnow() - timedelta(days=1))
    assert (empty["products"], empty["orders"]) == (0, 0)


async def test_an_order_from_an_earlier_period_does_not_count_but_the_catalog_does(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    shop: Any,  # noqa: F811
) -> None:
    tenant_id = await _sold_store(client, session_factory, shop)
    old = utcnow() - timedelta(days=40)
    await _write(
        session_factory, update(Order).where(Order.tenant_id == tenant_id).values(created_at=old)
    )
    await _write(
        session_factory,
        update(Product).where(Product.tenant_id == tenant_id).values(created_at=old),
    )
    usage = await _usage(client, REF, utcnow() - timedelta(days=5))
    assert (usage["products"], usage["orders"]) == (1, 0)


async def test_archiving_the_catalog_now_does_not_erase_the_use(
    client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    shop: Any,  # noqa: F811
) -> None:
    tenant_id = await _sold_store(client, session_factory, shop)
    products = update(Product).where(Product.tenant_id == tenant_id)
    since = utcnow() - timedelta(days=5)

    await _write(session_factory, products.values(status="archived", archived_at=utcnow()))
    assert (await _usage(client, REF, since))["products"] == 1

    # Gone since before the period started: this period never had it.
    before = since - timedelta(days=1)
    await _write(session_factory, products.values(status="archived", archived_at=before))
    assert (await _usage(client, REF, since))["products"] == 0


async def test_usage_is_internal_and_needs_a_known_store(client: AsyncClient) -> None:
    params = {"since": utcnow().isoformat()}
    assert (await client.get(f"{BASE}/{REF}/usage", params=params)).status_code in {401, 403}
    unknown = await client.get(f"{BASE}/{REF}/usage", params=params, headers=AGENTS)
    assert unknown.status_code == 404
    no_date = await client.get(f"{BASE}/{REF}/usage", headers=AGENTS)
    assert no_date.status_code == 422
