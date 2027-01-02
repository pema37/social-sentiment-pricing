"""
A store's costs are stored beside other changes of the same products (BUG-1171): on the PostgreSQL of
DATABASE_URL when that is a local one (CI's), since SQLite has no locks on rows.
"""

import asyncio
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.product import Product
from models.user import User
from services.integration.schemas import ItemCost
from services.integration.store_costs import fill_missing_costs
from tests.test_deletions_beside_other_requests import database  # noqa: F401  a schema of its own

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(120)]


async def test_a_product_that_is_being_changed_gets_its_cost_next_time(database):  # noqa: F811
    sessions = async_sessionmaker(database.engine(), class_=AsyncSession, expire_on_commit=False)
    async with sessions() as db:
        user = User(email="costs@example.com", hashed_password="x")
        db.add(user)
        await db.flush()
        store = Integration(
            user_id=user.id,
            platform=EcommercePlatform.SHOPIFY,
            store_url="https://costs.myshopify.com",
            status=IntegrationStatus.ACTIVE,
            access_token_encrypted=b"x",
            settings={"store_currency": "EUR"},
        )
        products = [Product(user_id=user.id, name=name, base_price=10, current_price=10) for name in ("a", "b", "c")]
        db.add_all([store, *products])
        await db.flush()
        for number, product in enumerate(products, 1):
            db.add(
                ProductIntegrationLink(
                    product_id=product.id,
                    integration_id=store.id,
                    external_product_id=str(number),
                    external_variant_id="1",
                )
            )
        await db.commit()

    async def fetch_costs(store_url, access_token, items):
        return {item: ItemCost(Decimal(item[0]) + Decimal("0.125"), "EUR") for item in items}

    async def fill() -> int:
        async with sessions() as db:
            return await fill_missing_costs(db, store, "token", SimpleNamespace(fetch_costs=fetch_costs))

    async def costs() -> list:
        async with sessions() as db:
            return list(
                (
                    await db.execute(select(Product.cost).where(Product.user_id == user.id).order_by(Product.name))
                ).scalars()
            )

    async with sessions() as other:  # somebody saves the second one
        await other.execute(select(Product).where(Product.id == products[1].id).with_for_update())
        assert await asyncio.wait_for(fill(), 20) == 2  # and nobody waits for that
        assert await costs() == [Decimal("1.13"), None, Decimal("3.13")]

    assert await fill() == 1
    assert await costs() == [Decimal("1.13"), Decimal("2.13"), Decimal("3.13")]
