"""A store item without variants is linked once (BUG-841): the migration, and two writers at once, on a real PostgreSQL.

On SQLite, where the other tests of the links run, no two transactions write at the same moment. The server is the
one of tests/test_r3b_newdb_init_db.py: a PostgreSQL that only these tests use, and without its programs (initdb,
pg_ctl) they are skipped.
"""

# ruff: noqa: F811

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.product import Product
from models.user import User
from services.integration.handlers.product_sync_handler import ProductSyncHandler
from services.integration.product_sync_service import ProductSyncService
from services.integration.repositories.link_repo import LinkRepository
from services.integration.repositories.product_repo import ProductRepository
from services.integration.schemas import ExternalProduct
from tests.test_a_post_is_stored_once import alembic, store
from tests.test_r3b_newdb_init_db import database, server  # noqa: F401  fixtures

pytestmark = [pytest.mark.slow, pytest.mark.timeout(600)]

NOON = datetime(2026, 12, 1, 12, tzinfo=UTC)
INDEX = "SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_link_integration_item_without_variant'"


@pytest.fixture(autouse=True)
def a_deletion_of_products_that_deletes(monkeypatch):
    """tests/test_cascade_delete.py leaves a module that is bound to its stand-ins for the models."""
    monkeypatch.delitem(sys.modules, "services.products.cascade_delete", raising=False)


@pytest.fixture
def merchant() -> User:
    return User(email="merchant@example.com", hashed_password="not-a-hash")


@pytest.fixture
def product(merchant) -> Product:
    return Product(user_id=merchant.id, name="Blue Widget", sku="BW-1", current_price=Decimal("9.50"))


@pytest_asyncio.fixture
async def sessions(database):
    url = database.environment["DATABASE_URL"].replace("postgresql://", "postgresql+asyncpg://")
    engine = create_async_engine(url, poolclass=NullPool)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


def a_shop(merchant: User, host: str = "shop.example") -> Integration:
    return Integration(
        user_id=merchant.id,
        platform=EcommercePlatform.WOOCOMMERCE,
        store_url=f"https://{host}",
        status=IntegrationStatus.ACTIVE,
        access_token_encrypted=b"-",
    )


def set_up(database, before_the_migration: bool = False) -> list[tuple]:
    """A new database, and the index as the model makes it."""
    returned, output = database.run("init_db.py")
    assert returned == 0, output
    of_the_model = database.sql(INDEX)
    assert of_the_model, "the model has no unique index"
    if before_the_migration:
        database.sql("UPDATE alembic_version SET version_num = 'links_once_001'")  # whatever came after it
        alembic(database, "downgrade", "mentions_once_001")
        assert database.sql(INDEX) == []
    return of_the_model


def test_the_migration_keeps_one_link_of_an_item(database, merchant, product):
    shop, another_shop = a_shop(merchant), a_shop(merchant, "another.example")
    of_a_sync = Product(user_id=merchant.id, name="Blue Widget", sku="WOOCOMMERCE-g: the merchant's own product")

    def link(item, price, *, to=product, of=shop, variant=None, on=True, pushed=None, pulled=None, made=0):
        """The price tells the links of an item apart: 1 is the one that stays. The times are hours after noon."""
        made, pushed, pulled = (None if h is None else NOON + timedelta(hours=h) for h in (made, pushed, pulled))
        return ProductIntegrationLink(
            product_id=to.id,
            integration_id=of.id,
            external_product_id=item,
            external_variant_id=variant,
            external_price=price,
            sync_enabled=on,
            created_at=made,
            last_price_push_at=pushed,
            last_price_pull_at=pulled,
        )

    of_the_model = set_up(database, before_the_migration=True)
    store(
        database,
        merchant,
        product,
        of_a_sync,
        shop,
        another_shop,
        link("a: only one is on", 2, on=False, pushed=9, pulled=9),
        link("a: only one is on", 1, made=5),
        link("b: pushed last", 3, pulled=9),
        link("b: pushed last", 2, pushed=1, pulled=9),
        link("b: pushed last", 1, pushed=2, made=5),
        link("c: read last", 3),
        link("c: read last", 2, pulled=1),
        link("c: read last", 1, pulled=2, made=5),
        link("d: the oldest", 2, made=2),
        link("d: the oldest", 1, made=1),
        link("e: in two stores", 1),
        link("e: in two stores", 1, of=another_shop),
        link("f: with variants", 1, variant="s"),
        link("f: with variants", 1, variant="m"),
        link("g: the merchant's own product", 2, to=of_a_sync, pulled=2),
        link("g: the merchant's own product", 1, pulled=1, made=5),
    )

    returned, output = database.run("alembic", "upgrade", "links_once_001")

    assert returned == 0, output
    assert output.count("Removed link ") == 7
    assert f"of product {of_a_sync.id}: item g: the merchant's own product of integration {shop.id}" in output
    assert database.sql("SELECT external_product_id, external_price FROM product_integration_links ORDER BY 1, 2") == [
        ("a: only one is on", 1),
        ("b: pushed last", 1),
        ("c: read last", 1),
        ("d: the oldest", 1),
        ("e: in two stores", 1),
        ("e: in two stores", 1),
        ("f: with variants", 1),
        ("f: with variants", 1),
        ("g: the merchant's own product", 1),
    ]
    assert database.sql(INDEX) == of_the_model


def test_a_busy_table_is_left_as_it_is(database):
    """start.sh tries again, twice; then the new version starts without the index, and the next deploy makes it."""
    set_up(database, before_the_migration=True)
    writer = database.connect()
    writer.autocommit = False
    writer.cursor().execute("LOCK TABLE product_integration_links IN ROW EXCLUSIVE MODE")  # as one who links an item

    returned, output = database.run("alembic", "upgrade", "links_once_001")
    writer.close()

    assert returned != 0
    assert "lock timeout" in output
    assert database.sql(INDEX) == []
    assert database.holds()[2] == [("mentions_once_001",)]
    alembic(database, "upgrade", "links_once_001")
    assert database.sql(INDEX)


async def has_to_wait(database, task: asyncio.Task) -> None:
    while not database.sql("SELECT 1 FROM pg_locks WHERE NOT granted"):
        assert not task.done(), task
        await asyncio.sleep(0.1)


async def test_a_relink_updates_a_link_made_at_the_same_moment(database, sessions, merchant, product):
    """
    The merchant's own link for the item is stored, and not yet committed, when the relink comes to the item. The
    database refuses a second one, and the relink looks the item up once more (BUG-680).
    """
    shop = a_shop(merchant)
    set_up(database)
    store(database, merchant, product, shop)
    items = [
        ExternalProduct("4711", "Blue Widget", 9.5, sku="BW-1"),
        ExternalProduct("4712", "Red Widget", 5, sku="RW-1"),
    ]

    async with sessions() as by_hand, sessions() as sync:
        await LinkRepository(by_hand).create(product.id, shop.id, "4711", None, None, None)
        await by_hand.flush()
        handler = ProductSyncHandler(sync, ProductRepository(sync), LinkRepository(sync), adopt_by_sku=True)
        relink = asyncio.create_task(handler.upsert_products(await sync.get(Integration, shop.id), items))
        await has_to_wait(database, relink)
        await by_hand.commit()
        created, _, _ = await relink
        await sync.commit()

    assert (created, handler.skipped.total()) == (1, 0)
    links = database.sql("SELECT external_product_id, external_price FROM product_integration_links ORDER BY 1")
    assert links == [("4711", 9.5), ("4712", 5)]


async def test_a_push_takes_the_link_that_its_webhook_is_making(database, sessions, merchant, product):
    """The webhook has made a product of the new item, and the push comes before the webhook's commit."""
    shop = a_shop(merchant)
    set_up(database)
    store(database, merchant, product, shop)

    async with sessions() as webhook, sessions() as push:
        copy = await ProductRepository(webhook).create(merchant.id, "Blue Widget", "WOOCOMMERCE-4711", 9.5, 9.5)
        its_link = await LinkRepository(webhook).create(copy.id, shop.id, "4711", None, 0.0, None)
        await webhook.flush()
        pushed = asyncio.create_task(
            ProductSyncService(push)._create_integration_link(product.id, shop.id, "4711", external_price=9.5)
        )
        await has_to_wait(database, pushed)
        await webhook.commit()
        link = await pushed

    assert (link.id, link.product_id, link.external_price) == (its_link.id, product.id, 9.5)
    assert database.sql("SELECT product_id FROM product_integration_links") == [(str(product.id),)]
    assert database.sql("SELECT id FROM products") == [(str(product.id),)]


async def test_a_push_lets_the_next_webhook_of_the_item_end_first(database, sessions, merchant, product):
    """It writes the product, then the link. Were they locked the other way round, each would wait for the other."""
    shop = a_shop(merchant)
    copy = Product(user_id=merchant.id, name="Blue Widget", sku="WOOCOMMERCE-4711")
    its_link = ProductIntegrationLink(product_id=copy.id, integration_id=shop.id, external_product_id="4711")
    set_up(database)
    store(database, merchant, product, copy, shop, its_link)

    async with sessions() as webhook, sessions() as push:
        (await webhook.get(Product, copy.id)).name = "Blue widget"
        await webhook.flush()
        pushed = asyncio.create_task(
            ProductSyncService(push)._create_integration_link(product.id, shop.id, "4711", external_price=9.5)
        )
        await has_to_wait(database, pushed)
        (await webhook.get(ProductIntegrationLink, its_link.id)).external_price = 1.0
        await webhook.commit()
        link = await pushed

    assert (link.id, link.product_id, link.external_price) == (its_link.id, product.id, 9.5)
    assert database.sql("SELECT id FROM products") == [(str(product.id),)]
