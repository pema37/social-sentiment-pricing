"""A product deleted while its price is on the way to the store: the deletion waits, and both succeed (BUG-1005).

On a real PostgreSQL, because SQLite has no locks on rows. The server is the one of
tests/test_r3b_newdb_init_db.py, and without its programs (initdb, pg_ctl) the test is skipped.
"""

# ruff: noqa: F811

import asyncio
import importlib
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.product import Product
from models.user import User
from tests.test_a_post_is_stored_once import store
from tests.test_r2b_push_variant_links import fresh, no_broadcast  # noqa: F401  fixtures
from tests.test_r3b_newdb_init_db import database, server  # noqa: F401  fixtures

pytestmark = [pytest.mark.slow, pytest.mark.timeout(600)]

SOMEONE_WAITS = "SELECT 1 FROM pg_stat_activity WHERE wait_event_type = 'Lock'"


async def test_a_deletion_waits_for_the_push_of_its_product(database, fresh, monkeypatch):
    """The push writes the product's link at its end. A deletion that has deleted the link by then, and waits
    for the product that the push has locked, ended in a deadlock: "A database error occurred"."""
    returned, output = database.run("init_db.py")
    assert returned == 0, output
    merchant = User(email="merchant@example.com", hashed_password="not-a-hash")
    product = Product(user_id=merchant.id, name="Blue Widget", current_price=Decimal("40"))
    shop = Integration(
        user_id=merchant.id,
        platform=EcommercePlatform.SHOPIFY,
        store_url="my-store.myshopify.com",
        status=IntegrationStatus.ACTIVE,
        access_token_encrypted=b"-",
    )
    link = ProductIntegrationLink(integration_id=shop.id, product_id=product.id, external_product_id="7")
    store(database, merchant, product, shop, link)
    fresh("services.products.cascade_delete")  # test_cascade_delete.py leaves one that is bound to stand-ins
    pushes, products = fresh("services.integration.price_push_service"), fresh("services.products.product_service")
    schemas = importlib.import_module("services.integration.schemas")
    at_the_store, go_on = asyncio.Event(), asyncio.Event()

    async def update_price(store_url, access_token, request):
        at_the_store.set()
        await go_on.wait()
        return schemas.PriceUpdateResponse(result=schemas.PriceUpdateResult.SUCCESS, external_product_id="7")

    monkeypatch.setattr(pushes.SyncService, "get_service", lambda platform: SimpleNamespace(update_price=update_price))
    monkeypatch.setattr(pushes, "decrypt_token", lambda encrypted: "a-token")
    url = database.environment["DATABASE_URL"].replace("postgresql://", "postgresql+asyncpg://")
    sessions = async_sessionmaker(create_async_engine(url, poolclass=NullPool), class_=AsyncSession)

    async with sessions() as db, sessions() as other_db:
        push = asyncio.create_task(pushes.PricePushService(db).push_price_to_platform(shop.id, product.id, 45.0))
        await at_the_store.wait()
        deletion = asyncio.create_task(products.ProductService(other_db).delete(product.id, merchant.id))
        while not database.sql(SOMEONE_WAITS):
            await asyncio.sleep(0.05)
        go_on.set()
        assert (await push)["success"] is True
        assert await deletion is True

    assert database.sql("SELECT id FROM products") == database.sql("SELECT id FROM product_integration_links") == []
