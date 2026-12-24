"""
The store sync's handler (services/integration/handlers/product_sync_handler.py), sync-a, 2026-12-21.

BUG-576: a link that already existed was given the product's compare-at price on every sync
(_update_existing; Shopify's product-level value is its first variant's), so every variant of a
product carried the first variant's. Only a new link got its variant's own. Every link now gets
its variant's own compare-at price; a product without variants, the product's own.

A failed fetch: sync_all_products ended the sync with SyncError("Failed to fetch products: <the
store client's error>"), and the sync task stores that text as the integration's error_message,
which the integrations page shows. The text is fixed now, and the log names the failure by a
code only. A fetch the store refused for its credentials (HTTP 401, "Unauthorized" from both
clients) and WooCommerce keys that cannot be read end the sync with CredentialsInvalidError, the
reconnect state, as a token that cannot be decrypted does, not with that text.

BUG-573 (decided): after a store is reconnected by deleting its integration and connecting it
again (the way out of Bug 313.01), the products earlier syncs made for Shopify variants without a
SKU (SKU "SHOPIFY-<variant id>") could never be linked again: the relink refused every SKU made
from a store's id. Shopify's ids are unique across all shops, so the merchant's relink
(adopt_by_sku) now links them, unless the product is linked to another item of the store or to
another store. A routine sync still never adopts, and a WooCommerce SKU made from a post id
(post ids repeat between sites) still never does. 2026-12-23: the same for the SKU the handler made
until 64fab63, "SHOPIFY-<product id>", which the relink did not look for.

The real handler and repositories on SQLite in memory (aiosqlite), with SAVEPOINTs through
SQLAlchemy's documented recipe; the store is a stand-in for the platform client.
"""

import importlib
import logging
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
from models.integration import (
    EcommercePlatform,
    Integration,
    IntegrationStatus,
    IntegrationSyncLog,
    ProductIntegrationLink,
)
from models.product import Product
from models.user import User

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

TABLES = [
    User.__table__,
    Product.__table__,
    Integration.__table__,
    ProductIntegrationLink.__table__,
    IntegrationSyncLog.__table__,  # deleting an integration loads its sync logs (the relationship)
]

FETCH_FAILED = "Could not fetch products from your store. Try again in a few minutes."
# A text no merchant may read and no log may keep: what a store's or an exception's text can say
REMOTE_TEXT = "REMOTE-qx9k <script>alert(1)</script>"
# Stands for woocommerce_service.ERROR_CREDENTIALS_UNREADABLE in parameters (resolved in the test)
UNREADABLE_KEYS = object()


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


class StoreStandIn:
    """The platform client: fetch_products answers `pages` in turn (a ProductSyncResult each); `calls` counts the fetches."""

    def __init__(self, results):
        self.results = list(results)
        self.calls = 0

    async def fetch_products(self, *, store_url, access_token, cursor, limit):
        self.calls += 1
        return self.results.pop(0)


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
        """Every integration of `platform` answers `pages`, one per fetch."""
        results = [
            schemas.ProductSyncResult(
                success=True,
                products=page,
                has_more=index < len(pages) - 1,
                next_cursor=f"after-{page[-1].id}" if index < len(pages) - 1 else None,
            )
            for index, page in enumerate(pages)
        ]
        client = StoreStandIn(results)
        monkeypatch.setitem(handlers.ProductSyncHandler._services, platform, client)
        return client

    def store_fails(platform, error):
        """Every integration of `platform` answers a failed fetch, with the client's `error`."""
        client = StoreStandIn([schemas.ProductSyncResult(success=False, error=error)])
        monkeypatch.setitem(handlers.ProductSyncHandler._services, platform, client)
        return client

    return SimpleNamespace(
        handlers=handlers,
        handler=handler,
        store=store,
        store_fails=store_fails,
        SyncError=handlers.SyncError,
        CredentialsInvalidError=handlers.CredentialsInvalidError,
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
    product = Product(
        user_id=merchant.id,
        name=name,
        sku=sku,
        base_price=Decimal(price),
        current_price=Decimal(price),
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


def variant(sync, variant_id, sku="", price=10.0, compare_at=None):
    """A Shopify variant as shopify_products parses one: "" for a variant without a SKU."""
    return sync.ExternalProductVariant(
        id=variant_id, title=f"Variant {variant_id}", price=price, sku=sku, compare_at_price=compare_at
    )


def shopify_item(sync, product_id, *variants, title=None):
    """A Shopify product as shopify_products._parse_graphql_product makes one: price, compare-at price
    and SKU are its first variant's."""
    first = variants[0]
    return sync.ExternalProduct(
        id=product_id,
        title=title or f"Item {product_id}",
        price=first.price,
        compare_at_price=first.compare_at_price,
        sku=first.sku,
        variants=list(variants),
    )


def woocommerce_item(sync, post_id, sku="", title=None, price=10.0, compare_at=None):
    """A WooCommerce simple product: no variants; '' when it has no SKU (woocommerce_service._parse_product)."""
    return sync.ExternalProduct(
        id=post_id, title=title or f"Item {post_id}", price=price, compare_at_price=compare_at, sku=sku, variants=None
    )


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


async def reconnect_like_the_merchant(db, merchant, old):
    """Bug 313.01's way out: the store's integration deleted and the store connected again.

    DELETE /api/v1/integrations/{id} of a disconnected integration deletes its sync logs (none
    here), its links and the row (routes/integrations/crud.py); OAuth then creates a new one.
    The merchant's products stay, with the SKUs the earlier syncs gave them.
    """
    statement = select(ProductIntegrationLink).where(ProductIntegrationLink.integration_id == old.id)
    for link in (await db.execute(statement)).scalars().all():
        await db.delete(link)
    await db.delete(old)
    await db.commit()
    return await a_store(db, merchant, old.platform, old.store_url)


# =====================================================================
# BUG-576: every link gets its variant's own compare-at price
# =====================================================================


class TestCompareAtPrices:
    async def test_a_variant_already_linked_gets_its_own_compare_at_price(self, sync, db, merchant, shop):
        """It got the product's (the first variant's) on every sync after the first."""
        sync.store(
            EcommercePlatform.SHOPIFY,
            [
                shopify_item(
                    sync,
                    "8001",
                    variant(sync, "44001", sku="MUG-S", price=10.0, compare_at=15.0),
                    variant(sync, "44002", sku="MUG-L", price=12.0, compare_at=30.0),
                    title="Mug",
                )
            ],
        )
        assert await sync.handler(db).sync_all_products(shop, "full") == (1, 1, 0)
        mug = (await products_by_sku(db, merchant.id))["MUG-S"]
        first = {link.external_variant_id: link.external_compare_at_price for link in await links_of(db, mug.id)}
        assert first == {"44001": 15.0, "44002": 30.0}  # new links: always their own

        # The next sync: the small mug at another compare-at price, the large one no longer on sale
        sync.store(
            EcommercePlatform.SHOPIFY,
            [
                shopify_item(
                    sync,
                    "8001",
                    variant(sync, "44001", sku="MUG-S", price=10.0, compare_at=18.0),
                    variant(sync, "44002", sku="MUG-L", price=12.0, compare_at=None),
                    title="Mug",
                )
            ],
        )
        assert await sync.handler(db).sync_all_products(shop, "full") == (0, 2, 0)

        second = {link.external_variant_id: link.external_compare_at_price for link in await links_of(db, mug.id)}
        assert second == {"44001": 18.0, "44002": None}

    async def test_a_product_without_variants_keeps_its_own(self, sync, db, merchant):
        store = await a_store(db, merchant, EcommercePlatform.WOOCOMMERCE, "https://mugs.example.com")
        sync.store(EcommercePlatform.WOOCOMMERCE, [woocommerce_item(sync, "123", sku="MUG-1", compare_at=20.0)])
        assert await sync.handler(db).sync_all_products(store, "full") == (1, 0, 0)
        mug = (await products_by_sku(db, merchant.id))["MUG-1"]

        for compare_at in (25.0, None):
            sync.store(
                EcommercePlatform.WOOCOMMERCE, [woocommerce_item(sync, "123", sku="MUG-1", compare_at=compare_at)]
            )
            assert await sync.handler(db).sync_all_products(store, "full") == (0, 1, 0)

            [link] = await links_of(db, mug.id)
            assert link.external_compare_at_price == compare_at

    async def test_a_variant_that_adopts_a_product_keeps_its_own(self, sync, db, merchant, shop):
        """The relink's adoption went through the same update and stored the product's value over the variant's.

        The product's compare-at price is whatever the client reports for the product (a
        WooCommerce variable product: the parent's); the link gets the variant's.
        """
        mine = await a_product(db, merchant, "MUG-1", name="Mug")
        item = sync.ExternalProduct(
            id="8001",
            title="Mug",
            price=12.0,
            compare_at_price=99.0,
            sku="",
            variants=[variant(sync, "44001", sku="MUG-1", price=12.0, compare_at=22.0)],
        )

        handler = sync.handler(db, adopt_by_sku=True)
        result = await handler.upsert_products(shop, [item])
        await db.commit()

        assert result == (0, 1, 0)
        [link] = await links_of(db, mine.id)
        assert (link.external_variant_id, link.external_compare_at_price) == ("44001", 22.0)


# =====================================================================
# A failed fetch: a fixed text, a code in the log; credentials: the reconnect state
# =====================================================================


class TestAFailedFetch:
    @pytest.mark.parametrize(
        "error, code",
        [
            (f"GraphQL error: Access denied for products field {REMOTE_TEXT}", "store_client_error"),
            ("Could not reach Shopify", "store_client_error"),
            ("HTTP 503", "http_503"),
            ("Rate limited", "rate_limited"),
            ("Service temporarily unavailable", "circuit_open"),
            (None, "no_error_text"),
        ],
    )
    async def test_it_ends_the_sync_with_a_fixed_text_and_logs_a_code(
        self, sync, db, merchant, shop, caplog, error, code
    ):
        mug = await a_product(db, merchant, "MUG-1", name="Mug")
        await a_link(db, mug, shop, "8001", "44001")
        sync.store_fails(EcommercePlatform.SHOPIFY, error)

        with caplog.at_level(logging.INFO):
            with pytest.raises(sync.SyncError) as raised:
                await sync.handler(db).sync_all_products(shop, "full")

        assert str(raised.value) == FETCH_FAILED
        assert sync.handlers.FETCH_FAILED_MESSAGE == FETCH_FAILED
        assert f"({code})" in caplog.text
        assert "REMOTE-qx9k" not in caplog.text
        assert [link.sync_enabled for link in await links_of(db, mug.id)] == [True]  # nothing unlinked

    @pytest.mark.parametrize(
        "platform, error, code",
        [
            (EcommercePlatform.WOOCOMMERCE, "Unauthorized", "unauthorized"),
            (EcommercePlatform.SHOPIFY, "Unauthorized", "unauthorized"),
            (EcommercePlatform.WOOCOMMERCE, UNREADABLE_KEYS, "credentials_unreadable"),
        ],
    )
    async def test_credentials_the_store_refuses_ask_for_a_reconnect(
        self, sync, db, merchant, caplog, platform, error, code
    ):
        """Not the new text: the sync task records CredentialsInvalidError as the reconnect state."""
        if error is UNREADABLE_KEYS:
            error = importlib.import_module("services.integration.woocommerce_service").ERROR_CREDENTIALS_UNREADABLE
        url = "widgets.myshopify.com" if platform == EcommercePlatform.SHOPIFY else "https://mugs.example.com"
        store = await a_store(db, merchant, platform, url)
        mug = await a_product(db, merchant, "MUG-1", name="Mug")
        await a_link(db, mug, store, "8001", None)
        sync.store_fails(platform, error)

        with caplog.at_level(logging.INFO):
            with pytest.raises(sync.CredentialsInvalidError) as raised:
                await sync.handler(db).sync_all_products(store, "full")

        assert not isinstance(raised.value, sync.SyncError)
        assert (raised.value.store_url, raised.value.integration_id) == (url, str(store.id))
        assert f"({code})" in caplog.text
        assert [link.sync_enabled for link in await links_of(db, mug.id)] == [True]

    async def test_a_token_that_cannot_be_decrypted_still_asks_for_a_reconnect(self, sync, db, shop, monkeypatch):
        def cannot_decrypt(ciphertext):
            raise ValueError("Cannot decrypt token: the key does not match")

        monkeypatch.setattr(sync.handlers, "decrypt_token", cannot_decrypt)
        client = sync.store_fails(EcommercePlatform.SHOPIFY, "HTTP 500")

        with pytest.raises(sync.CredentialsInvalidError) as raised:
            await sync.handler(db).sync_all_products(shop, "full")

        assert raised.value.detail == "the stored token cannot be decrypted"
        assert client.calls == 0


# =====================================================================
# BUG-573 (decided): the relink after a reconnect links Shopify items without a SKU
# =====================================================================


def mug_without_a_sku(sync):
    """A Shopify product whose two variants have no SKU: an earlier sync made "SHOPIFY-44001" for it."""
    return shopify_item(
        sync, "8001", variant(sync, "44001", price=12.0), variant(sync, "44002", price=14.0), title="Mug"
    )


async def a_reconnected_shopify_store(sync, db, merchant):
    """The store synced (its products made), then its integration deleted and connected again; the new one, and the mug."""
    old = await a_store(db, merchant, EcommercePlatform.SHOPIFY, "widgets.myshopify.com")
    sync.store(EcommercePlatform.SHOPIFY, [mug_without_a_sku(sync)])
    assert await sync.handler(db).sync_all_products(old, "full") == (1, 1, 0)
    [mug] = (await products_by_sku(db, merchant.id)).values()
    assert mug.sku == "SHOPIFY-44001"
    new = await reconnect_like_the_merchant(db, merchant, old)
    assert await links_of(db, mug.id) == []
    return new, mug


# The SKUs syncs have made for mug_without_a_sku: from its first variant's id, and from the product's.
MADE_UP_SKUS = pytest.mark.parametrize("made_up_sku", ["SHOPIFY-44001", "SHOPIFY-8001"])


class TestTheRelinkOfShopifyItemsWithoutASku:
    async def test_a_product_made_by_the_sync_of_before_64fab63_is_linked(self, sync, db, merchant, shop):
        """It ended as (1, 1, 0): a second product for the same item, and the first one without a link."""
        mug = await a_product(db, merchant, "SHOPIFY-8001", name="Mug")
        sync.store(EcommercePlatform.SHOPIFY, [mug_without_a_sku(sync)])

        handler = sync.handler(db, adopt_by_sku=True)
        result = await handler.sync_all_products(shop, "full")

        assert result == (0, 2, 0)
        assert dict(handler.skipped) == {}
        assert list(await products_by_sku(db, merchant.id)) == ["SHOPIFY-8001"]
        assert {
            (link.external_product_id, link.external_variant_id, link.sync_enabled)
            for link in await links_of(db, mug.id)
        } == {("8001", "44001", True), ("8001", "44002", True)}

    async def test_a_routine_sync_makes_no_second_product_for_it(self, sync, db, merchant, shop):
        mug = await a_product(db, merchant, "SHOPIFY-8001", name="Mug")
        sync.store(EcommercePlatform.SHOPIFY, [mug_without_a_sku(sync)])

        handler = sync.handler(db)
        result = await handler.sync_all_products(shop, "full")

        assert result == (0, 0, 0)
        assert dict(handler.skipped) == {sync.handlers.SKIP_SKU_TAKEN: 1}
        assert list(await products_by_sku(db, merchant.id)) == ["SHOPIFY-8001"]
        assert await links_of(db, mug.id) == []

    async def test_with_a_product_of_each_kind_the_variants_is_linked(self, sync, db, merchant, shop):
        """The newer one: what a sync between the two kinds made is the product with the latest history."""
        older = await a_product(db, merchant, "SHOPIFY-8001", name="Mug")
        newer = await a_product(db, merchant, "SHOPIFY-44001", name="Mug")
        sync.store(EcommercePlatform.SHOPIFY, [mug_without_a_sku(sync)])

        assert await sync.handler(db, adopt_by_sku=True).sync_all_products(shop, "full") == (0, 2, 0)

        assert (len(await links_of(db, newer.id)), len(await links_of(db, older.id))) == (2, 0)

    async def test_an_item_with_a_sku_is_not_looked_for_under_its_id(self, sync, db, merchant, shop):
        """Its SKU says which product it is."""
        other = await a_product(db, merchant, "SHOPIFY-8001")
        sync.store(EcommercePlatform.SHOPIFY, [shopify_item(sync, "8001", variant(sync, "44001", sku="MUG"))])

        assert await sync.handler(db, adopt_by_sku=True).sync_all_products(shop, "full") == (1, 0, 0)

        assert sorted(await products_by_sku(db, merchant.id)) == ["MUG", "SHOPIFY-8001"]
        assert await links_of(db, other.id) == []

    async def test_after_a_reconnect_the_relink_links_the_existing_product(self, sync, db, merchant):
        new, mug = await a_reconnected_shopify_store(sync, db, merchant)
        sync.store(EcommercePlatform.SHOPIFY, [mug_without_a_sku(sync)])

        handler = sync.handler(db, adopt_by_sku=True)
        result = await handler.sync_all_products(new, "full")

        assert result == (0, 2, 0)
        assert dict(handler.skipped) == {}
        assert list(await products_by_sku(db, merchant.id)) == ["SHOPIFY-44001"]  # no second product
        links = sorted(
            (link.external_product_id, link.external_variant_id, link.sync_enabled)
            for link in await links_of(db, mug.id)
        )
        assert links == [("8001", "44001", True), ("8001", "44002", True)]
        assert {link.integration_id for link in await links_of(db, mug.id)} == {new.id}

    async def test_after_a_reconnect_a_routine_sync_still_skips_it(self, sync, db, merchant):
        """Counted as a SKU taken: the advice to relink the store's products is what helps here."""
        new, mug = await a_reconnected_shopify_store(sync, db, merchant)
        sync.store(EcommercePlatform.SHOPIFY, [mug_without_a_sku(sync)])

        handler = sync.handler(db)
        result = await handler.sync_all_products(new, "full")

        assert result == (0, 0, 0)
        assert dict(handler.skipped) == {sync.handlers.SKIP_SKU_TAKEN: 1}
        assert await links_of(db, mug.id) == []
        assert list(await products_by_sku(db, merchant.id)) == ["SHOPIFY-44001"]

    async def test_a_woocommerce_item_without_a_sku_is_still_refused(self, sync, db, merchant):
        """WooCommerce post ids repeat between sites: "WOOCOMMERCE-123" may name another site's item."""
        old = await a_store(db, merchant, EcommercePlatform.WOOCOMMERCE, "https://mugs.example.com")
        sync.store(EcommercePlatform.WOOCOMMERCE, [woocommerce_item(sync, "123", title="Blue Mug", price=12.0)])
        assert await sync.handler(db).sync_all_products(old, "full") == (1, 0, 0)
        mug = (await products_by_sku(db, merchant.id))["WOOCOMMERCE-123"]
        new = await reconnect_like_the_merchant(db, merchant, old)
        sync.store(EcommercePlatform.WOOCOMMERCE, [woocommerce_item(sync, "123", title="Blue Mug", price=12.0)])

        handler = sync.handler(db, adopt_by_sku=True)
        result = await handler.sync_all_products(new, "full")

        assert result == (0, 0, 0)
        assert dict(handler.skipped) == {sync.handlers.SKIP_GENERATED_SKU_TAKEN: 1}
        assert await links_of(db, mug.id) == []

    @MADE_UP_SKUS
    async def test_a_product_with_an_active_link_to_another_store_is_still_refused(
        self, sync, db, merchant, shop, made_up_sku
    ):
        other = await a_store(db, merchant, EcommercePlatform.SHOPIFY, "outlet.myshopify.com")
        mug = await a_product(db, merchant, made_up_sku, name="Mug")
        await a_link(db, mug, other, "8001", "44001")

        handler = sync.handler(db, adopt_by_sku=True)
        result = await handler.upsert_products(shop, [mug_without_a_sku(sync)])
        await db.commit()

        assert result == (0, 0, 0)
        assert dict(handler.skipped) == {sync.handlers.SKIP_SKU_LINKED_TO_ANOTHER_STORE: 1}
        assert [(link.integration_id, link.sync_enabled) for link in await links_of(db, mug.id)] == [(other.id, True)]

    @MADE_UP_SKUS
    async def test_a_product_linked_to_another_item_of_the_store_is_still_refused(
        self, sync, db, merchant, shop, made_up_sku
    ):
        mug = await a_product(db, merchant, made_up_sku, name="Mug")
        await a_link(db, mug, shop, "8009", "44009")

        handler = sync.handler(db, adopt_by_sku=True)
        result = await handler.upsert_products(shop, [mug_without_a_sku(sync)])
        await db.commit()

        assert result == (0, 0, 0)
        assert dict(handler.skipped) == {sync.handlers.SKIP_DUPLICATE_SKU_IN_STORE: 1}
        assert [link.external_product_id for link in await links_of(db, mug.id)] == ["8009"]

    @MADE_UP_SKUS
    async def test_a_disabled_link_to_another_store_does_not_stop_it(self, sync, db, merchant, shop, made_up_sku):
        """As for a store SKU: only an active link to another store keeps the product there."""
        other = await a_store(db, merchant, EcommercePlatform.SHOPIFY, "outlet.myshopify.com")
        mug = await a_product(db, merchant, made_up_sku, name="Mug")
        await a_link(db, mug, other, "8001", "44001", sync_enabled=False)

        handler = sync.handler(db, adopt_by_sku=True)
        result = await handler.upsert_products(shop, [mug_without_a_sku(sync)])
        await db.commit()

        assert result == (0, 2, 0)
        assert {
            (link.integration_id, link.external_variant_id, link.sync_enabled) for link in await links_of(db, mug.id)
        } == {
            (other.id, "44001", False),
            (shop.id, "44001", True),
            (shop.id, "44002", True),
        }
