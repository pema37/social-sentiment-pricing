"""
The store sync's handler on a real AsyncSession: which store products it links, adopts or skips
(round 2b, 2026-12-11).

workers-r2-1 / missed-1 (BUG-324's SKU adoption). A routine sync adopted the merchant's product
with a store item's SKU whenever no active link of the same store held it. That re-linked a
product the merchant had unlinked (DELETE /api/v1/products/{id}/link/{integration_id} deletes the
link row; its docstring promises that price changes are no longer pushed), linked a product that
is linked to another store, and merged unrelated SKU-less products of two WooCommerce stores
through the generated SKU "WOOCOMMERCE-<post id>" (post ids repeat between sites).

Decided by the owner: a routine sync never adopts an existing product by SKU. A store product
whose SKU belongs to an existing product that has no link to it is skipped (in its SAVEPOINT) and
counted, by a fixed reason, in ProductSyncHandler.skipped; nothing is re-linked. Adoption happens
only for a handler made with adopt_by_sku=True (a sync started that way), and even then only for
a real store SKU (never a generated one) and only when the product has no active link to another
store.

OQ4: the one-pass sync (sync_all_products: WooCommerce, Shopify stores of one page) failed as a
whole on one product's error. Each product now runs in a SAVEPOINT of its own there too; a
product that fails is skipped and counted, the sync's other products are kept, and a skipped
product's link is not taken for gone.

missed-2: WooCommerce links still in the form migration cbc9741ade41 gave them (variant id =
product id, "(X, X)") were counted as missing by the mass-unlink guard, which then refused every
full sync of such a store. A (X, X) link now counts as seen when the store returned product X
without variants, the key (X, None) the sync gives it.

The real handler and repositories on SQLite in memory (aiosqlite), with SAVEPOINTs through
SQLAlchemy's documented recipe; the store is a stand-in for the platform client.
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
def sync(monkeypatch):
    """The handler, its repositories and the store schemas, imported for real; decrypt_token a stand-in."""
    handlers = importlib.import_module("services.integration.handlers.product_sync_handler")
    links = importlib.import_module("services.integration.repositories.link_repo")
    products = importlib.import_module("services.integration.repositories.product_repo")
    schemas = importlib.import_module("services.integration.schemas")
    monkeypatch.setattr(handlers, "decrypt_token", lambda ciphertext: "token")

    def handler(db, **kwargs):
        return handlers.ProductSyncHandler(db, products.ProductRepository(db), links.LinkRepository(db), **kwargs)

    def store(platform, *pages):
        """The store's fetch_products answers `pages`, one per call, for every integration of `platform`."""
        remaining = list(pages)

        class Store:
            async def fetch_products(self, *, store_url, access_token, cursor, limit):
                page = remaining.pop(0)
                return schemas.ProductSyncResult(
                    success=True,
                    products=page,
                    has_more=bool(remaining),
                    next_cursor=f"after-{page[-1].id}" if remaining else None,
                )

            async def fetch_products_by_id(self, store_url, access_token, product_ids):
                """A WooCommerce store is asked about the products its pages did not have (BUG-666): it has none."""
                return schemas.ProductSyncResult(success=True, products=[])

        monkeypatch.setitem(handlers.ProductSyncHandler._services, platform, Store())

    return SimpleNamespace(
        handlers=handlers,
        handler=handler,
        store=store,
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
        # What the database refuses here: a product named "Refused", stored or renamed
        for when in ("INSERT", "UPDATE"):
            await connection.exec_driver_sql(
                f"CREATE TRIGGER refuse_a_product_{when.lower()} BEFORE {when} ON products "
                "WHEN NEW.name = 'Refused' BEGIN SELECT RAISE(ABORT, 'refused by the test'); END"
            )
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db(engine):
    """Configured like the worker's sessions (get_task_session_maker: expire_on_commit=False)."""
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session


@pytest_asyncio.fixture
async def merchant(db):
    user = User(id=uuid4(), email="merchant@example.com", username="merchant", hashed_password="x")
    db.add(user)
    await db.commit()
    return user


async def a_store(db, merchant, platform, store_url):
    integration = Integration(
        id=uuid4(),
        user_id=merchant.id,
        platform=platform,
        store_url=store_url,
        access_token_encrypted=b"ciphertext",
        status=IntegrationStatus.ACTIVE,
    )
    db.add(integration)
    await db.commit()
    return integration


@pytest_asyncio.fixture
async def shop(db, merchant):
    """The merchant's Shopify store."""
    return await a_store(db, merchant, EcommercePlatform.SHOPIFY, "widgets.myshopify.com")


async def a_product(db, merchant, sku, name="Added by hand", price="9.00"):
    """A product of the merchant's, as the products page creates one: no link."""
    product = Product(
        user_id=merchant.id,
        name=name,
        sku=sku,
        base_price=Decimal(price),
        current_price=Decimal("8.50"),  # the pricing engine's
        min_price=Decimal("7.00"),
        keywords=["mine"],
    )
    db.add(product)
    await db.commit()
    return product


async def a_link(db, product, integration, external_product_id, external_variant_id, sync_enabled=True):
    link = ProductIntegrationLink(
        product_id=product.id,
        integration_id=integration.id,
        external_product_id=external_product_id,
        external_variant_id=external_variant_id,
        external_price=float(product.base_price),
        sync_enabled=sync_enabled,
    )
    db.add(link)
    await db.commit()
    return link


def shopify_item(sync, product_id, sku, title=None, price=10.0):
    """A Shopify store product with one variant (Shopify gives every product at least one)."""
    variant = sync.ExternalProductVariant(id=f"{product_id}-v1", title="Default", price=price, sku=sku)
    return sync.ExternalProduct(id=product_id, title=title or f"Item {product_id}", price=price, variants=[variant])


def woocommerce_item(sync, post_id, sku=None, title=None, price=10.0):
    """A WooCommerce simple product: no variants; '' when it has no SKU (woocommerce_service._parse_product)."""
    return sync.ExternalProduct(id=post_id, title=title or f"Item {post_id}", price=price, sku=sku or "", variants=None)


async def products_by_sku(db, user_id):
    result = await db.execute(
        select(Product).where(Product.user_id == user_id).execution_options(populate_existing=True)
    )
    return {product.sku: product for product in result.scalars().all()}


async def links_of(db, product_id):
    result = await db.execute(
        select(ProductIntegrationLink)
        .where(ProductIntegrationLink.product_id == product_id)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


async def unlink_like_the_route(db, product_id, integration_id):
    """What DELETE /api/v1/products/{product_id}/link/{integration_id} does (routes/product_sync.py)."""
    statement = select(ProductIntegrationLink).where(
        ProductIntegrationLink.product_id == product_id, ProductIntegrationLink.integration_id == integration_id
    )
    link = (await db.execute(statement)).scalars().first()
    assert link is not None, "nothing to unlink"
    await importlib.import_module("services.integration.unlinked_items").unlink(db, link)
    await db.commit()


# =====================================================================
# A routine sync does not adopt by SKU
# =====================================================================


class TestARoutineSyncDoesNotAdoptBySku:
    async def test_a_product_the_merchant_unlinked_stays_unlinked(self, sync, db, merchant, shop):
        sync.store(EcommercePlatform.SHOPIFY, [shopify_item(sync, "gid-mug", "MUG-1", title="Mug", price=12.0)])
        assert await sync.handler(db).sync_all_products(shop, "full") == (1, 0, 0)
        mug = (await products_by_sku(db, merchant.id))["MUG-1"]
        await unlink_like_the_route(db, mug.id, shop.id)

        # The next sync: the store still has the item, at a new price
        sync.store(EcommercePlatform.SHOPIFY, [shopify_item(sync, "gid-mug", "MUG-1", title="Mug XL", price=15.0)])
        handler = sync.handler(db)
        result = await handler.sync_all_products(shop, "full")

        assert result == (0, 0, 0)
        assert await links_of(db, mug.id) == []  # nothing is pushed to the store item again
        assert dict(handler.skipped) == {sync.handlers.SKIP_UNLINKED_BY_MERCHANT: 1}
        mug = (await products_by_sku(db, merchant.id))["MUG-1"]
        assert (mug.name, mug.base_price) == ("Mug", Decimal("12.00"))  # the store no longer writes to it
        assert len(await products_by_sku(db, merchant.id)) == 1

    async def test_the_chunk_path_leaves_it_unlinked_too(self, sync, db, merchant, shop):
        mug = await a_product(db, merchant, "MUG-1", name="Mug")
        await a_link(db, mug, shop, "gid-mug", "gid-mug-v1")
        await unlink_like_the_route(db, mug.id, shop.id)
        chunk = [
            shopify_item(sync, "gid-a", "A-1"),
            shopify_item(sync, "gid-mug", "MUG-1", title="Mug XL", price=15.0),
            shopify_item(sync, "gid-b", "B-1"),
        ]

        handler = sync.handler(db)
        result = await handler.upsert_products(shop, chunk)
        await db.commit()  # what the chunk task does next

        assert result == (2, 0, 0)
        assert await links_of(db, mug.id) == []
        assert dict(handler.skipped) == {sync.handlers.SKIP_UNLINKED_BY_MERCHANT: 1}
        assert set(await products_by_sku(db, merchant.id)) == {"MUG-1", "A-1", "B-1"}

    async def test_a_product_added_by_hand_with_a_store_items_sku_is_not_linked(self, sync, db, merchant, shop):
        mine = await a_product(db, merchant, "MUG-1")

        handler = sync.handler(db)
        result = await handler.upsert_products(shop, [shopify_item(sync, "gid-mug", "MUG-1", title="Mug")])
        await db.commit()

        assert result == (0, 0, 0)
        assert await links_of(db, mine.id) == []
        mine = (await products_by_sku(db, merchant.id))["MUG-1"]
        assert (mine.name, mine.base_price, mine.keywords) == ("Added by hand", Decimal("9.00"), ["mine"])

    async def test_a_product_whose_only_link_to_the_store_was_disabled_is_not_adopted(self, sync, db, merchant, shop):
        """The store item was deleted (a full sync disabled its link) and re-created under a new id."""
        mug = await a_product(db, merchant, "MUG-1")
        await a_link(db, mug, shop, "gid-old-mug", "gid-old-mug-v1", sync_enabled=False)

        handler = sync.handler(db)
        result = await handler.upsert_products(shop, [shopify_item(sync, "gid-mug", "MUG-1")])
        await db.commit()

        assert result == (0, 0, 0)
        assert [(link.external_product_id, link.sync_enabled) for link in await links_of(db, mug.id)] == [
            ("gid-old-mug", False)
        ]
        assert dict(handler.skipped) == {sync.handlers.SKIP_SKU_TAKEN: 1}

    async def test_a_sku_another_item_of_the_store_holds_is_counted_as_a_duplicate(self, sync, db, merchant, shop):
        cap = await a_product(db, merchant, "CAP-1", name="Cap")
        await a_link(db, cap, shop, "gid-cap", "gid-cap-v1")

        handler = sync.handler(db)
        result = await handler.upsert_products(shop, [shopify_item(sync, "gid-cap-2", "CAP-1")])
        await db.commit()

        assert result == (0, 0, 0)
        assert [link.external_product_id for link in await links_of(db, cap.id)] == ["gid-cap"]
        assert dict(handler.skipped) == {sync.handlers.SKIP_DUPLICATE_SKU_IN_STORE: 1}

    async def test_a_product_linked_to_another_store_is_not_linked_and_the_log_says_why(self, sync, db, merchant, shop):
        other_store = await a_store(db, merchant, EcommercePlatform.SHOPIFY, "outlet.myshopify.com")
        mug = await a_product(db, merchant, "MUG-1", name="Mug")
        await a_link(db, mug, other_store, "gid-outlet-mug", "gid-outlet-mug-v1")

        handler = sync.handler(db)
        result = await handler.upsert_products(shop, [shopify_item(sync, "gid-mug", "MUG-1", title="Other mug")])
        await db.commit()

        assert result == (0, 0, 0)
        # Not "SKU already used ... relink the store's products": relinking would not help
        assert dict(handler.skipped) == {sync.handlers.SKIP_SKU_LINKED_TO_ANOTHER_STORE: 1}
        assert [link.integration_id for link in await links_of(db, mug.id)] == [other_store.id]

    async def test_two_woocommerce_stores_products_without_a_sku_are_not_merged(self, sync, db, merchant):
        """Post ids repeat between WordPress sites: store B's item 123 is not store A's item 123."""
        store_a = await a_store(db, merchant, EcommercePlatform.WOOCOMMERCE, "https://mugs.example.com")
        store_b = await a_store(db, merchant, EcommercePlatform.WOOCOMMERCE, "https://garden.example.com")
        sync.store(EcommercePlatform.WOOCOMMERCE, [woocommerce_item(sync, "123", title="Blue Mug", price=12.0)])
        assert await sync.handler(db).sync_all_products(store_a, "full") == (1, 0, 0)

        sync.store(
            EcommercePlatform.WOOCOMMERCE,
            [
                woocommerce_item(sync, "123", title="Garden Hose", price=30.0),
                woocommerce_item(sync, "124", sku="RAKE-1", title="Rake", price=20.0),
            ],
        )
        handler = sync.handler(db)
        result = await handler.sync_all_products(store_b, "full")

        assert result == (1, 0, 0)  # the rake
        assert dict(handler.skipped) == {sync.handlers.SKIP_GENERATED_SKU_TAKEN: 1}
        products = await products_by_sku(db, merchant.id)
        mug = products["WOOCOMMERCE-123"]
        assert (mug.name, mug.base_price) == ("Blue Mug", Decimal("12.00"))
        assert [(link.integration_id, link.external_product_id) for link in await links_of(db, mug.id)] == [
            (store_a.id, "123")
        ]
        assert set(products) == {"WOOCOMMERCE-123", "RAKE-1"}


# =====================================================================
# Adoption, for a sync started with adopt_by_sku=True
# =====================================================================


class TestAdoptionWhenTheSyncAsksForIt:
    async def test_a_product_with_the_store_items_sku_is_adopted(self, sync, db, merchant, shop):
        mine = await a_product(db, merchant, "MUG-1")

        handler = sync.handler(db, adopt_by_sku=True)
        result = await handler.upsert_products(shop, [shopify_item(sync, "gid-mug", "MUG-1", title="Mug", price=12.0)])
        await db.commit()

        assert result == (0, 1, 0)  # an existing product: counted as updated
        assert dict(handler.skipped) == {}
        [link] = await links_of(db, mine.id)
        assert (link.integration_id, link.external_product_id, link.external_variant_id, link.sync_enabled) == (
            shop.id,
            "gid-mug",
            "gid-mug-v1",
            True,
        )
        mine = (await products_by_sku(db, merchant.id))["MUG-1"]
        # The store's fields come from the store; the merchant's and the pricing engine's stay
        assert (mine.name, mine.base_price) == ("Mug", Decimal("12.00"))
        assert (mine.current_price, mine.min_price, mine.keywords) == (Decimal("8.50"), Decimal("7.00"), ["mine"])

    async def test_a_product_the_merchant_unlinked_is_linked_again_when_asked(self, sync, db, merchant, shop):
        mug = await a_product(db, merchant, "MUG-1", name="Mug")
        await a_link(db, mug, shop, "gid-mug", "gid-mug-v1")
        await unlink_like_the_route(db, mug.id, shop.id)
        sync.store(EcommercePlatform.SHOPIFY, [shopify_item(sync, "gid-mug", "MUG-1", title="Mug")])

        result = await sync.handler(db, adopt_by_sku=True).sync_all_products(shop, "full")

        assert result == (0, 1, 0)
        assert [link.external_variant_id for link in await links_of(db, mug.id)] == ["gid-mug-v1"]

    async def test_a_product_linked_to_another_store_is_not_adopted(self, sync, db, merchant, shop):
        other_store = await a_store(db, merchant, EcommercePlatform.SHOPIFY, "outlet.myshopify.com")
        mug = await a_product(db, merchant, "MUG-1", name="Mug")
        await a_link(db, mug, other_store, "gid-outlet-mug", "gid-outlet-mug-v1")

        handler = sync.handler(db, adopt_by_sku=True)
        result = await handler.upsert_products(shop, [shopify_item(sync, "gid-mug", "MUG-1", title="Other mug")])
        await db.commit()

        assert result == (0, 0, 0)
        assert dict(handler.skipped) == {sync.handlers.SKIP_SKU_LINKED_TO_ANOTHER_STORE: 1}
        assert [link.integration_id for link in await links_of(db, mug.id)] == [other_store.id]
        assert (await products_by_sku(db, merchant.id))["MUG-1"].name == "Mug"

    async def test_a_disabled_link_to_another_store_does_not_stop_the_adoption(self, sync, db, merchant, shop):
        other_store = await a_store(db, merchant, EcommercePlatform.SHOPIFY, "outlet.myshopify.com")
        mug = await a_product(db, merchant, "MUG-1", name="Mug")
        await a_link(db, mug, other_store, "gid-outlet-mug", "gid-outlet-mug-v1", sync_enabled=False)

        handler = sync.handler(db, adopt_by_sku=True)
        result = await handler.upsert_products(shop, [shopify_item(sync, "gid-mug", "MUG-1")])
        await db.commit()

        assert result == (0, 1, 0)
        assert {(link.integration_id, link.sync_enabled) for link in await links_of(db, mug.id)} == {
            (other_store.id, False),
            (shop.id, True),
        }

    async def test_a_generated_sku_is_never_adopted(self, sync, db, merchant):
        store_a = await a_store(db, merchant, EcommercePlatform.WOOCOMMERCE, "https://mugs.example.com")
        store_b = await a_store(db, merchant, EcommercePlatform.WOOCOMMERCE, "https://garden.example.com")
        sync.store(EcommercePlatform.WOOCOMMERCE, [woocommerce_item(sync, "123", title="Blue Mug", price=12.0)])
        await sync.handler(db).sync_all_products(store_a, "full")
        mug = (await products_by_sku(db, merchant.id))["WOOCOMMERCE-123"]
        await unlink_like_the_route(db, mug.id, store_a.id)  # not linked anywhere now

        handler = sync.handler(db, adopt_by_sku=True)
        result = await handler.upsert_products(store_b, [woocommerce_item(sync, "123", title="Garden Hose")])
        await db.commit()

        assert result == (0, 0, 0)
        assert dict(handler.skipped) == {sync.handlers.SKIP_GENERATED_SKU_TAKEN: 1}
        assert await links_of(db, mug.id) == []
        assert (await products_by_sku(db, merchant.id))["WOOCOMMERCE-123"].name == "Blue Mug"


# =====================================================================
# The one-pass sync: one product's failure costs that product only (OQ4)
# =====================================================================


class TestTheOnePassSyncSkipsAFailingProduct:
    async def test_a_product_the_database_refuses_costs_that_product_only(self, sync, db, merchant):
        store = await a_store(db, merchant, EcommercePlatform.WOOCOMMERCE, "https://mugs.example.com")
        sync.store(
            EcommercePlatform.WOOCOMMERCE,
            [
                woocommerce_item(sync, "1", sku="A-1"),
                woocommerce_item(sync, "2", sku="R-1", title="Refused"),
                woocommerce_item(sync, "3", sku="B-1"),
            ],
        )

        handler = sync.handler(db)
        result = await handler.sync_all_products(store, "full")

        assert result == (2, 0, 0)
        assert dict(handler.skipped) == {sync.handlers.SKIP_NOT_SAVED: 1}
        products = await products_by_sku(db, merchant.id)
        assert set(products) == {"A-1", "B-1"}
        assert [link.external_product_id for link in await links_of(db, products["B-1"].id)] == ["3"]

    async def test_duplicate_skus_in_the_store_cost_the_second_item_only(self, sync, db, merchant, shop):
        """Shopify allows one SKU on several items: the sync used to stop at the second one."""
        sync.store(
            EcommercePlatform.SHOPIFY,
            [
                shopify_item(sync, "gid-x", "DUP-1"),
                shopify_item(sync, "gid-y", "DUP-1"),
                shopify_item(sync, "gid-b", "B-1"),
            ],
        )

        handler = sync.handler(db)
        result = await handler.sync_all_products(shop, "full")

        assert result == (2, 0, 0)
        assert dict(handler.skipped) == {sync.handlers.SKIP_DUPLICATE_SKU_IN_STORE: 1}
        products = await products_by_sku(db, merchant.id)
        assert [link.external_product_id for link in await links_of(db, products["DUP-1"].id)] == ["gid-x"]
        assert "B-1" in products

    async def test_a_skipped_product_keeps_its_link(self, sync, db, merchant, shop):
        """A product skipped for an error is no evidence that the store deleted it."""
        mug = await a_product(db, merchant, "MUG-1", name="Mug")
        await a_link(db, mug, shop, "gid-mug", "gid-mug-v1")
        mug_id = mug.id  # the SAVEPOINT's rollback expires the instance the sync changed
        sync.store(
            EcommercePlatform.SHOPIFY,
            [shopify_item(sync, "gid-mug", "MUG-1", title="Refused"), shopify_item(sync, "gid-b", "B-1")],
        )

        handler = sync.handler(db)
        result = await handler.sync_all_products(shop, "full")

        assert result == (1, 0, 0)
        assert dict(handler.skipped) == {sync.handlers.SKIP_NOT_SAVED: 1}
        [link] = await links_of(db, mug_id)
        assert link.sync_enabled is True
        assert (await products_by_sku(db, merchant.id))["MUG-1"].name == "Mug"

    @pytest.mark.parametrize(
        "looks_too_early",
        [
            {"find_by_external_product": {}},  # and the database refuses a second link
            {"find_by_external_product": {}, "find_any_by_external_product": None},  # and its SKU's product has one
        ],
        ids=["the first look", "both looks for the item"],
    )
    async def test_an_item_stored_meanwhile_is_updated(self, sync, db, merchant, shop, monkeypatch, looks_too_early):
        """BUG-680: a webhook, another sync or "Link again" stored it after this one had looked for it."""
        mug = await a_product(db, merchant, "MUG-1", name="Mug")
        await a_link(db, mug, shop, "gid-mug", "gid-mug-v1")
        mug_id = mug.id
        handler = sync.handler(db)

        def too_early_at_first(look, nothing):
            looks = []

            async def answer(*item):
                looks.append(item)
                return await look(*item) if len(looks) > 1 else nothing

            return answer

        for name, nothing in looks_too_early.items():
            monkeypatch.setattr(handler.link_repo, name, too_early_at_first(getattr(handler.link_repo, name), nothing))
        item = shopify_item(sync, "gid-mug", "MUG-1", title="Mug XL", price=15.0)
        item.variants.append(sync.ExternalProductVariant(id="gid-mug-v2", title="Large", price=17.0, sku="MUG-2"))
        result = await handler.upsert_products(shop, [item, shopify_item(sync, "gid-b", "B-1")])
        await db.commit()

        assert (result, dict(handler.skipped), handler.skipped_store_ids) == ((1, 2, 0), {}, set())
        assert {link.external_variant_id: link.external_price for link in await links_of(db, mug_id)} == {
            "gid-mug-v1": 15.0,
            "gid-mug-v2": 17.0,
        }
        products = await products_by_sku(db, merchant.id)
        assert (set(products), products["MUG-1"].name) == ({"MUG-1", "B-1"}, "Mug XL")


# =====================================================================
# WooCommerce links in the migrated (X, X) form (missed-2)
# =====================================================================


class TestLinksInTheMigratedForm:
    @staticmethod
    async def migrated_store(db, merchant, post_ids):
        """A WooCommerce store whose products are linked as (X, X): migration cbc9741ade41's form."""
        store = await a_store(db, merchant, EcommercePlatform.WOOCOMMERCE, "https://shop.example.com")
        for post_id in post_ids:
            product = await a_product(db, merchant, f"SKU-{post_id}", name=f"Item {post_id}", price="10.00")
            await a_link(db, product, store, post_id, post_id)
        return store

    async def test_a_store_with_one_product_deleted_completes_its_full_sync(self, sync, db, merchant):
        post_ids = [str(100 + n) for n in range(12)]
        store = await self.migrated_store(db, merchant, post_ids)
        sync.store(
            EcommercePlatform.WOOCOMMERCE,
            [
                woocommerce_item(sync, post_id, sku=f"SKU-{post_id}", title=f"Item {post_id}")
                for post_id in post_ids[:11]
            ],
        )

        result = await sync.handler(db).sync_all_products(store, "full")

        # The 11 found get a link in the sync's own form; every (X, X) link is disabled, the
        # deleted item's included (as before round 2)
        assert result == (0, 11, 12)
        links = list(
            (
                await db.execute(
                    select(ProductIntegrationLink)
                    .where(ProductIntegrationLink.integration_id == store.id)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )
        active = sorted((link.external_product_id, link.external_variant_id) for link in links if link.sync_enabled)
        assert active == [(post_id, None) for post_id in post_ids[:11]]

    async def test_most_of_a_migrated_store_missing_is_still_refused(self, sync, db, merchant):
        post_ids = [str(100 + n) for n in range(30)]
        store = await self.migrated_store(db, merchant, post_ids)
        sync.store(
            EcommercePlatform.WOOCOMMERCE,
            [
                woocommerce_item(sync, post_id, sku=f"SKU-{post_id}", title=f"Item {post_id}")
                for post_id in post_ids[:5]
            ],
        )

        # 25 of the store's 30 items: the guard counts store items, not links (2026-12-14); the
        # 5 items found have two active links each, (X, X) and (X, None), until disable_missing
        with pytest.raises(sync.SyncError, match="25 of the 30"):
            await sync.handler(db).sync_all_products(store, "full")

        active = (
            await db.execute(
                select(ProductIntegrationLink).where(
                    ProductIntegrationLink.integration_id == store.id, ProductIntegrationLink.sync_enabled
                )
            )
        ).scalars()
        assert len(list(active)) == 35  # nothing was unlinked
