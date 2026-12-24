"""
The prices a store sync gives a product that it already knows (ProductSyncHandler, 2026-12-23).

A store product with several variants is one product here, with one link per variant. Its price is
that of the variant whose link was made first.

  * BUG-641: every variant wrote its own price to base_price in turn. The first sync stored the
    first variant's (as current_price), every later one left the last variant's: a shirt sold at
    10, 15 and 20 had base price 20 and current price 10, and the product list showed a change of
    -50% that nobody had made. Now base_price follows the one variant the price came from (for
    each product, when the variants are linked to different ones).
  * BUG-643: a product stored while the store had no price for it (WooCommerce announces a draft
    when it is first saved) kept current_price 0: later syncs wrote base_price only. Now it takes
    the first price the store has for it, with the PriceHistory row of every price change.
  * updates_base_price=False (the product webhooks): base_price stays, but for that first price.

The real handler and repositories on SQLite in memory (aiosqlite), as in
tests/test_product_sync_real_session.py.
"""

import importlib
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import DateTime, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import PriceHistory
from models.product import Product
from models.user import User

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

TABLES = [
    User.__table__,
    Product.__table__,
    Integration.__table__,
    ProductIntegrationLink.__table__,
    PriceHistory.__table__,
]
SHIRT = {"small": 10.0, "medium": 15.0, "large": 20.0}


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    """SQLite has no JSONB; its JSON type stores the same documents."""
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    """Uuids in a text column (a column declared UUID has NUMERIC affinity in SQLite)."""
    return "CHAR(32)"


class _TimestampTZ(SQLITE_DATETIME):
    """DateTime(timezone=True) as Postgres timestamptz behaves: stored in UTC, read back aware."""

    def bind_processor(self, dialect):
        process = super().bind_processor(dialect)

        def to_utc(value):
            if isinstance(value, datetime) and value.tzinfo is not None:
                value = value.astimezone(UTC)
            return process(value)

        return to_utc if self.timezone else process

    def result_processor(self, dialect, coltype):
        process = super().result_processor(dialect, coltype)

        def as_utc(value):
            value = process(value)
            return value if value is None else value.replace(tzinfo=UTC)

        return as_utc if self.timezone else process


@pytest.fixture(scope="module", autouse=True)
def unload_modules_imported_by_tests():
    """Once this file has run, unload the core/services modules its tests imported.

    The handler imports core.encryption and the store clients, here under conftest's mocked
    core.config; left in sys.modules, those copies would reach the next test file.
    """
    loaded_before = set(sys.modules)
    yield
    for name in set(sys.modules) - loaded_before:
        if name.partition(".")[0] not in ("core", "services"):
            continue
        module = sys.modules.pop(name)
        parent_name, _, attribute = name.rpartition(".")
        if getattr(sys.modules.get(parent_name), attribute, None) is module:
            delattr(sys.modules[parent_name], attribute)


@pytest_asyncio.fixture
async def db():
    """A session configured like the worker's (expire_on_commit=False), SAVEPOINTs included."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}

    @event.listens_for(engine.sync_engine, "connect")
    def _driver_leaves_transactions_alone(dbapi_connection, connection_record):
        dbapi_connection.isolation_level = None

    @event.listens_for(engine.sync_engine, "begin")
    def _begin(connection):
        connection.exec_driver_sql("BEGIN")

    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def store(db):
    """
    A merchant's Shopify store, and what the tests do with it:
    - sync(prices, **handler options): the store has the shirt at `prices` (variant -> price) and
      is synced; returns the counts;
    - shirt(): (base_price, current_price) as stored now;
    - link_prices(): variant -> the price of its link.
    """
    handlers = importlib.import_module("services.integration.handlers.product_sync_handler")
    links = importlib.import_module("services.integration.repositories.link_repo")
    products = importlib.import_module("services.integration.repositories.product_repo")
    schemas = importlib.import_module("services.integration.schemas")
    user = User(id=uuid4(), email="merchant@example.com", username="merchant", hashed_password="x")
    integration = Integration(
        id=uuid4(),
        user_id=user.id,
        platform=EcommercePlatform.SHOPIFY,
        store_url="widgets.myshopify.com",
        access_token_encrypted=b"ciphertext",
        status=IntegrationStatus.ACTIVE,
    )
    db.add_all([user, integration])
    await db.commit()

    async def sync(prices, **options):
        variants = [
            schemas.ExternalProductVariant(id=name, title=name, price=price, sku=f"SHIRT-{name}")
            for name, price in prices.items()
        ]
        first = variants[0]
        shirt = schemas.ExternalProduct(id="shirt", title="Shirt", price=first.price, sku=first.sku, variants=variants)
        handler = handlers.ProductSyncHandler(db, products.ProductRepository(db), links.LinkRepository(db), **options)
        counts = await handler.upsert_products(integration, [shirt])
        await db.commit()
        return counts

    async def rows_of(table):
        """The table's rows as stored now."""
        return (await db.execute(select(table).execution_options(populate_existing=True))).scalars().all()

    async def product():
        [stored] = await rows_of(Product)
        return stored

    async def shirt():
        stored = await product()
        return float(stored.base_price), float(stored.current_price)

    async def base_prices():
        return {product.sku: float(product.base_price) for product in await rows_of(Product)}

    async def stored_links():
        return {row.external_variant_id: row for row in await rows_of(ProductIntegrationLink)}

    async def link_prices():
        return {variant: link.external_price for variant, link in (await stored_links()).items()}

    async def history():
        return [
            (float(row.old_price), float(row.new_price), row.change_reason, row.user_id)
            for row in await rows_of(PriceHistory)
        ]

    return SimpleNamespace(
        db=db,
        user_id=user.id,
        sync=sync,
        product=product,
        shirt=shirt,
        base_prices=base_prices,
        links=stored_links,
        link_prices=link_prices,
        history=history,
    )


class TestTheBasePriceOfAProductWithVariants:
    async def test_syncing_again_changes_nothing(self, store):
        assert await store.sync(SHIRT) == (1, 2, 0)
        assert await store.shirt() == (10.0, 10.0)

        for _ in range(2):
            assert await store.sync(SHIRT) == (0, 3, 0)

            assert await store.shirt() == (10.0, 10.0)
            assert await store.link_prices() == SHIRT

    async def test_it_follows_the_variant_the_price_came_from(self, store):
        await store.sync(SHIRT)

        await store.sync({**SHIRT, "small": 12.0})

        assert await store.shirt() == (12.0, 10.0)  # current_price is the pricing engine's
        assert await store.link_prices() == {**SHIRT, "small": 12.0}

    async def test_another_variants_price_does_not_change_it(self, store):
        await store.sync(SHIRT)

        await store.sync({**SHIRT, "large": 25.0})

        assert await store.shirt() == (10.0, 10.0)
        assert await store.link_prices() == {**SHIRT, "large": 25.0}

    async def test_the_order_of_the_variants_in_the_store_does_not_matter(self, store):
        await store.sync(SHIRT)

        await store.sync(dict(reversed(SHIRT.items())))

        assert await store.shirt() == (10.0, 10.0)

    async def test_when_that_variant_is_gone_the_next_oldest_counts(self, store):
        """As for the live price: PriceSyncService reads the product's oldest active link."""
        await store.sync(SHIRT)

        await store.sync({"large": 20.0, "medium": 15.0})

        assert await store.shirt() == (15.0, 10.0)

    async def test_a_new_variant_does_not_change_it(self, store):
        await store.sync({"small": 10.0})

        await store.sync({"extra large": 30.0, "small": 10.0})

        assert await store.shirt() == (10.0, 10.0)
        assert await store.link_prices() == {"small": 10.0, "extra large": 30.0}

    async def test_links_made_at_the_same_moment_are_told_apart_by_their_id(self, store):
        """The order PriceSyncService and the price push use: created_at, then id."""
        await store.sync(SHIRT)
        links = await store.links()
        moment = datetime(2026, 12, 23, tzinfo=UTC)
        for number, name in ((3, "small"), (1, "medium"), (2, "large")):
            links[name].created_at = moment
            links[name].id = UUID(int=number)
        await store.db.commit()

        await store.sync(SHIRT)

        assert await store.shirt() == (15.0, 10.0)

    async def test_the_oldest_link_counts_whatever_its_id_is(self, store):
        await store.sync(SHIRT)
        links = await store.links()
        for number, name in ((3, "small"), (2, "medium"), (1, "large")):
            links[name].created_at = datetime(2026, 12, 23, tzinfo=UTC) - timedelta(days=number)
            links[name].id = UUID(int=number)
        await store.db.commit()

        await store.sync(SHIRT)

        assert await store.shirt() == (10.0, 10.0)

    async def test_variants_linked_to_different_products_price_their_own(self, store):
        """
        Links made by hand, or before variants shared a product: the medium and the large belong
        to another product of the merchant, which has to follow its own oldest link.
        """
        await store.sync(SHIRT)
        links = await store.links()
        other = Product(user_id=store.user_id, name="Shirt", sku="BIG", base_price=15, current_price=15)
        store.db.add(other)
        await store.db.flush()
        links["medium"].product_id = links["large"].product_id = other.id
        await store.db.commit()

        await store.sync({"small": 11.0, "medium": 16.0, "large": 21.0})

        assert await store.base_prices() == {"SHIRT-small": 11.0, "BIG": 16.0}


class TestAProductStoredWithoutAPrice:
    @pytest.mark.parametrize("options", [{}, {"updates_base_price": False}], ids=["full-sync", "webhook"])
    @pytest.mark.parametrize("no_price", [None, 0.0])
    async def test_takes_the_first_price_the_store_has(self, store, no_price, options):
        await store.sync({"only": no_price})
        assert await store.shirt() == (0.0, 0.0)

        await store.sync({"only": 25.0}, **options)

        assert await store.shirt() == (25.0, 25.0)
        assert await store.link_prices() == {"only": 25.0}
        assert await store.history() == [(0.0, 25.0, "sync", store.user_id)]

    async def test_a_draft_that_is_still_without_one_stays_as_it_is(self, store):
        await store.sync({"only": None})

        await store.sync({"only": 0.0})

        assert await store.shirt() == (0.0, 0.0)
        assert await store.history() == []

    async def test_and_only_the_first(self, store):
        await store.sync({"only": None})
        await store.sync({"only": 25.0})

        await store.sync({"only": 30.0})

        assert await store.shirt() == (30.0, 25.0)
        assert len(await store.history()) == 1

    async def test_that_of_the_variant_whose_link_is_the_oldest(self, store):
        await store.sync({"small": None, "medium": None})

        await store.sync({"small": 10.0, "medium": 15.0})

        assert await store.shirt() == (10.0, 10.0)
        assert await store.history() == [(0.0, 10.0, "sync", store.user_id)]

    async def test_a_base_price_the_merchant_entered_stays_in_a_webhook(self, store):
        await store.sync({"only": None})
        (await store.product()).base_price = Decimal("22.00")
        await store.db.commit()

        await store.sync({"only": 25.0}, updates_base_price=False)

        assert await store.shirt() == (22.0, 25.0)

    async def test_no_price_is_no_change(self, store):
        await store.sync({"only": 25.0})

        await store.sync({"only": None})

        assert await store.shirt() == (25.0, 25.0)
        assert await store.history() == []


class TestWithoutUpdatingTheBasePrice:
    async def test_the_links_follow_the_store_and_the_product_keeps_its_prices(self, store):
        await store.sync(SHIRT)

        await store.sync({"small": 12.0, "medium": 16.0, "large": 21.0}, updates_base_price=False)

        assert await store.shirt() == (10.0, 10.0)
        assert await store.link_prices() == {"small": 12.0, "medium": 16.0, "large": 21.0}

    async def test_a_new_product_gets_both_prices(self, store):
        await store.sync(SHIRT, updates_base_price=False)

        assert await store.shirt() == (10.0, 10.0)
