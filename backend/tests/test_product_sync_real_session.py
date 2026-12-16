"""
ProductSyncHandler.upsert_products on a real AsyncSession (BUG-324, fixed 2026-12-11).

The chunk path of a store sync: sync_tasks fetches one page of the store's products, hands
them to upsert_products and commits once. Before the fix, a variant whose SKU the merchant
already had on a product was created as a second product; uq_products_user_id_sku rejected
its flush, which left the session unusable: every later product of the chunk failed too, the
commit raised, and the task retried into the same clash. Now, with the real handler and
repositories on SQLite in memory (aiosqlite):

  * an unlinked product of the same merchant with that SKU is adopted: linked to the store's
    variant through the link and update path, no second product. Since round 2b
    (2026-12-11, workers-r2-1) only by a sync started with adopt_by_sku=True: a routine sync
    skips that store product (tests/test_r2b_sync_store_products.py);
  * a product with that SKU that is linked to another item of the same store is left alone:
    that one store product is skipped, the products around it are stored;
  * any product the database refuses costs that product only: each product runs in a
    SAVEPOINT of its own.

SAVEPOINT through the sqlite3 driver needs SQLAlchemy's documented recipe ("Serializable
isolation / Savepoints / Transactional DDL (asyncio version)"): the driver's own transaction
handling is switched off and SQLAlchemy emits BEGIN itself.
"""

import importlib
import sys
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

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
from models.product import Product
from models.user import User

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

TABLES = [User.__table__, Product.__table__, Integration.__table__, ProductIntegrationLink.__table__]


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


@pytest.fixture
def sync():
    """The handler, its repositories and the store schemas, imported for real."""
    handlers = importlib.import_module("services.integration.handlers.product_sync_handler")
    links = importlib.import_module("services.integration.repositories.link_repo")
    products = importlib.import_module("services.integration.repositories.product_repo")
    schemas = importlib.import_module("services.integration.schemas")

    def handler(db, **kwargs):
        return handlers.ProductSyncHandler(db, products.ProductRepository(db), links.LinkRepository(db), **kwargs)

    return SimpleNamespace(
        handler=handler,
        SyncError=handlers.SyncError,
        ExternalProduct=schemas.ExternalProduct,
        ExternalProductVariant=schemas.ExternalProductVariant,
    )


@pytest_asyncio.fixture
async def engine():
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
        # What the database refuses here: a product named "Refused"
        await connection.exec_driver_sql(
            "CREATE TRIGGER refuse_a_product BEFORE INSERT ON products WHEN NEW.name = 'Refused' "
            "BEGIN SELECT RAISE(ABORT, 'refused by the test'); END"
        )
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db(engine):
    """Configured like the worker's sessions (get_task_session_maker: expire_on_commit=False)."""
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session


@pytest_asyncio.fixture
async def store(db):
    """A merchant, their Shopify store, a product of theirs that is linked to it and one that is not."""
    user = User(id=uuid4(), email="merchant@example.com", username="merchant", hashed_password="x")
    integration = Integration(
        id=uuid4(),
        user_id=user.id,
        platform=EcommercePlatform.SHOPIFY,
        store_url="widgets.myshopify.com",
        access_token_encrypted=b"ciphertext",
        status=IntegrationStatus.ACTIVE,
    )
    unlinked = Product(
        user_id=user.id,
        name="Mug (added by hand)",
        sku="MUG-1",
        base_price=Decimal("9.00"),
        current_price=Decimal("8.50"),  # the pricing engine's
        min_price=Decimal("7.00"),
        keywords=["mug"],
    )
    linked = Product(
        user_id=user.id, name="Cap", sku="CAP-1", base_price=Decimal("15.00"), current_price=Decimal("15.00")
    )
    db.add_all([user, integration, unlinked, linked])
    await db.flush()
    db.add(
        ProductIntegrationLink(
            product_id=linked.id,
            integration_id=integration.id,
            external_product_id="gid-cap",
            external_variant_id="gid-cap-v1",
            external_price=15.0,
        )
    )
    await db.commit()
    return SimpleNamespace(user=user, integration=integration, unlinked=unlinked, linked=linked)


def store_product(sync, product_id, sku, title=None, price=10.0):
    """One store product with one variant."""
    variant = sync.ExternalProductVariant(id=f"{product_id}-v1", title="Default", price=price, sku=sku)
    return sync.ExternalProduct(id=product_id, title=title or f"Product {product_id}", price=price, variants=[variant])


async def products_of(db, user_id):
    result = await db.execute(
        select(Product).where(Product.user_id == user_id).execution_options(populate_existing=True)
    )
    return {product.sku: product for product in result.scalars().all()}


async def links_of(db, product_id):
    result = await db.execute(select(ProductIntegrationLink).where(ProductIntegrationLink.product_id == product_id))
    return list(result.scalars().all())


async def test_an_unlinked_product_with_the_variants_sku_is_adopted(sync, db, store):
    """By a sync started with adopt_by_sku=True (round 2b, 2026-12-11: this test pinned adoption by every sync)."""
    chunk = [
        store_product(sync, "gid-a", "A-1"),
        store_product(sync, "gid-mug", "MUG-1", title="Mug", price=12.0),
        store_product(sync, "gid-b", "B-1"),
    ]

    result = await sync.handler(db, adopt_by_sku=True).upsert_products(store.integration, chunk)
    await db.commit()  # what the chunk task does next

    assert result == (2, 1, 0)
    products = await products_of(db, store.user.id)
    assert set(products) == {"A-1", "MUG-1", "B-1", "CAP-1"}  # no second MUG-1
    mug = products["MUG-1"]
    assert mug.id == store.unlinked.id
    [link] = await links_of(db, mug.id)
    assert (link.integration_id, link.external_product_id, link.external_variant_id) == (
        store.integration.id,
        "gid-mug",
        "gid-mug-v1",
    )
    assert link.sync_enabled is True
    assert link.external_price == 12.0
    # The store's fields come from the store; the merchant's and the pricing engine's stay
    assert (mug.name, mug.base_price) == ("Mug", Decimal("12.00"))
    assert (mug.current_price, mug.min_price, mug.keywords) == (Decimal("8.50"), Decimal("7.00"), ["mug"])


async def test_a_product_whose_sku_is_linked_to_another_store_item_is_skipped(sync, db, store):
    chunk = [
        store_product(sync, "gid-a", "A-1"),
        store_product(sync, "gid-cap-2", "CAP-1"),  # CAP-1 is linked to gid-cap already
        store_product(sync, "gid-b", "B-1"),
    ]

    result = await sync.handler(db).upsert_products(store.integration, chunk)
    await db.commit()

    assert result == (2, 0, 0)
    products = await products_of(db, store.user.id)
    assert set(products) == {"A-1", "MUG-1", "B-1", "CAP-1"}
    [link] = await links_of(db, store.linked.id)
    assert link.external_product_id == "gid-cap"


async def test_a_product_the_database_refuses_costs_that_product_only(sync, db, store):
    chunk = [
        store_product(sync, "gid-a", "A-1"),
        store_product(sync, "gid-r", "R-1", title="Refused"),
        store_product(sync, "gid-b", "B-1"),
    ]

    result = await sync.handler(db).upsert_products(store.integration, chunk)
    await db.commit()

    assert result == (2, 0, 0)
    products = await products_of(db, store.user.id)
    assert set(products) == {"A-1", "MUG-1", "B-1", "CAP-1"}
    assert [link.external_product_id for link in await links_of(db, products["B-1"].id)] == ["gid-b"]


async def test_a_product_whose_only_link_to_the_store_was_disabled_is_adopted(sync, db, store):
    """A link the last full sync disabled (its store item was deleted) does not hold the SKU.

    By a sync started with adopt_by_sku=True (round 2b, 2026-12-11: this test pinned adoption by
    every sync; a routine sync skips it, tests/test_r2b_sync_store_products.py)."""
    db.add(
        ProductIntegrationLink(
            product_id=store.unlinked.id,
            integration_id=store.integration.id,
            external_product_id="gid-old-mug",
            external_variant_id="gid-old-mug-v1",
            sync_enabled=False,
        )
    )
    await db.commit()

    result = await sync.handler(db, adopt_by_sku=True).upsert_products(
        store.integration, [store_product(sync, "gid-mug", "MUG-1")]
    )
    await db.commit()

    assert result == (0, 1, 0)
    links = {link.external_product_id: link.sync_enabled for link in await links_of(db, store.unlinked.id)}
    assert links == {"gid-old-mug": False, "gid-mug": True}


async def test_two_store_products_with_one_sku_keep_the_first(sync, db, store):
    """Duplicate SKUs in the store: the first is created, the second is skipped, nothing else is lost."""
    chunk = [
        store_product(sync, "gid-x", "DUP-1"),
        store_product(sync, "gid-y", "DUP-1"),
        store_product(sync, "gid-b", "B-1"),
    ]

    result = await sync.handler(db).upsert_products(store.integration, chunk)
    await db.commit()

    assert result == (2, 0, 0)
    products = await products_of(db, store.user.id)
    assert [link.external_product_id for link in await links_of(db, products["DUP-1"].id)] == ["gid-x"]
    assert "B-1" in products
