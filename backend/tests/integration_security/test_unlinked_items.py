"""
A store item the merchant unlinked stays unlinked (BUG-575, 2026-12-23).

Unlinking one variant of a product deletes its link. The next sync found the item's other variants
linked and linked this one again, and price changes went to it once more; since product webhooks work
(BUG-640), the next change of the item in the store did the same within seconds.

The routes, the services and the database (SQLite) are real; the store is a stand-in for the platform's
client.
"""

import importlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from slowapi.errors import RateLimitExceeded
from sqlalchemy import event
from sqlmodel import SQLModel, select

from .conftest import BACKEND_URL

pytestmark = pytest.mark.timeout(300)

ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes"
SHIRT = "632910392"

# The class itself, kept before any fixture replaces httpx.AsyncClient.
_REAL_ASYNC_CLIENT = httpx.AsyncClient


@pytest_asyncio.fixture
async def sqlite(sqlite):
    """conftest's database, with SAVEPOINTs that can be rolled back (see test_product_webhooks.py)."""
    history = importlib.import_module("models.price_history").PriceHistory.__table__

    def prepare(connection):
        SQLModel.metadata.create_all(connection, tables=[history])
        connection.commit()
        connection.connection.dbapi_connection.isolation_level = None

    async with sqlite.engine.connect() as connection:
        await connection.run_sync(prepare)

    @event.listens_for(sqlite.engine.sync_engine, "begin")
    def _begin(connection):
        connection.exec_driver_sql("BEGIN")

    return sqlite


@pytest.fixture(scope="module")
def modules(real_application_modules):
    def route(name):
        path = ROUTES / f"{name}.py"
        spec = importlib.util.spec_from_file_location(f"unlinked_items_{path.stem}_routes", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    return SimpleNamespace(
        product_sync=route("product_sync"),
        links=route("integrations/links"),
        handler=importlib.import_module("services.integration.handlers.product_sync_handler"),
        sync=importlib.import_module("services.integration.sync_service"),
        schemas=importlib.import_module("services.integration.schemas"),
        products=importlib.import_module("services.integration.repositories.product_repo").ProductRepository,
        link_repo=importlib.import_module("services.integration.repositories.link_repo").LinkRepository,
        unlinked=importlib.import_module("services.integration.unlinked_items"),
        encrypt=importlib.import_module("core.encryption").encrypt_token,
    )


@pytest_asyncio.fixture
async def api(modules, session_factory, user_id):
    """A client for the routes, signed in as `user_id`."""
    rate_limit = importlib.import_module("core.rate_limit")
    get_session = importlib.import_module("db.session").get_session
    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.include_router(modules.product_sync.router, prefix="/api/v1")
    app.include_router(modules.links.router, prefix="/api/v1/integrations")

    async def request_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = request_session
    app.dependency_overrides[modules.product_sync.get_current_user] = lambda: SimpleNamespace(id=user_id)
    rate_limit.limiter.reset()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url=BACKEND_URL) as client:
        yield client
    rate_limit.limiter.reset()


class Shop:
    """A merchant's connected store, and what is stored here for it."""

    def __init__(self, *, api, integration_id, platform, sessions, tables, modules, monkeypatch):
        self._api = api
        self.id = integration_id
        self.platform = platform
        self._sessions = sessions
        self._tables = tables
        self._modules = modules
        self._monkeypatch = monkeypatch
        self.skipped: dict = {}

    def item(self, item_id=SHIRT, prices=None, *, price=10.0, sku="SHIRT"):
        """A product as the store has it: a variant per item of `prices`, or one without variants."""
        variants = [
            self._modules.schemas.ExternalProductVariant(id=variant, title=variant, price=value, sku=f"{sku}-{variant}")
            for variant, value in (prices or {}).items()
        ]
        return self._modules.schemas.ExternalProduct(
            id=item_id, title="Shirt", price=price, sku=sku, variants=variants or None, variants_complete=True
        )

    async def full_sync(self, *pages, between_pages=None, relink=False) -> tuple:
        """What the sync worker does; `pages` are lists of items, `between_pages` runs before the second one."""
        remaining = list(pages)

        class Store:
            async def fetch_products(self, *, store_url, access_token, cursor, limit):
                if between_pages and len(remaining) < len(pages):
                    await between_pages()
                page = remaining.pop(0)
                return schemas.ProductSyncResult(
                    success=True, products=page, has_more=bool(remaining), next_cursor="next" if remaining else None
                )

        schemas = self._modules.schemas
        self._monkeypatch.setitem(self._modules.handler.ProductSyncHandler._services, self.platform, Store())
        async with self._sessions() as session:
            handler = self._handler(session, adopt_by_sku=relink)
            integration = await session.get(self._tables.Integration, self.id)
            counts = await handler.sync_all_products(integration, "full")
            await session.commit()
        self.skipped = dict(handler.skipped)
        return counts

    async def chunk(self, *items) -> tuple:
        """What a chunk of a large Shopify store's sync does."""
        async with self._sessions() as session:
            handler = self._handler(session)
            integration = await session.get(self._tables.Integration, self.id)
            counts = await handler.upsert_products(integration, list(items))
            await session.commit()
        self.skipped = dict(handler.skipped)
        return counts

    async def webhook(self, item) -> None:
        """What a product webhook does with the product it is about."""
        async with self._sessions() as session:
            await self._modules.sync.SyncService(session).sync_single_product(self.id, item.id, "update", item)

    def _handler(self, session, **options):
        modules = self._modules
        return modules.handler.ProductSyncHandler(
            session, modules.products(session), modules.link_repo(session), **options
        )

    async def links(self) -> dict:
        """The links that are on: (store product, variant) -> the store's price."""
        async with self._sessions() as session:
            rows = (await session.execute(select(self._tables.ProductIntegrationLink))).scalars().all()
        return {
            (row.external_product_id, row.external_variant_id): row.external_price
            for row in rows
            if row.integration_id == self.id and row.sync_enabled
        }

    async def product_ids(self) -> list:
        async with self._sessions() as session:
            return [row.id for row in (await session.execute(select(self._tables.Product))).scalars().all()]

    async def link_id(self, variant, item_id=SHIRT):
        async with self._sessions() as session:
            rows = (await session.execute(select(self._tables.ProductIntegrationLink))).scalars().all()
        [found] = [
            row.id
            for row in rows
            if (row.integration_id, row.external_product_id, row.external_variant_id) == (self.id, item_id, variant)
        ]
        return found

    async def unlink(self, *variants, item_id=SHIRT) -> None:
        """The merchant clicks Unlink on the product's page, once per variant."""
        for variant in variants:
            [product_id] = await self.product_ids()
            link_id = await self.link_id(variant, item_id)
            response = await self._api.delete(
                f"/api/v1/products/{product_id}/link/{self.id}", params={"link_id": str(link_id)}
            )
            assert response.status_code == 200, response.text

    async def status(self) -> dict:
        """What the product's page is told."""
        [product_id] = await self.product_ids()
        response = await self._api.get(f"/api/v1/products/{product_id}/sync-status")
        assert response.status_code == 200, response.text
        return response.json()

    async def settings(self, new=None):
        async with self._sessions() as session:
            integration = await session.get(self._tables.Integration, self.id)
            if new is not None:
                integration.settings = new
                await session.commit()
            return integration.settings


@pytest_asyncio.fixture
async def connect(api, modules, session_factory, tables, user_id, monkeypatch):
    """connect("shopify" | "woocommerce") -> the Shop, connected and active."""
    platforms = tables.EcommercePlatform

    async def make(platform: str) -> Shop:
        shopify = platform == "shopify"
        async with session_factory() as session:
            integration = tables.Integration(
                user_id=user_id,
                platform=platforms.SHOPIFY if shopify else platforms.WOOCOMMERCE,
                store_url="widgets.myshopify.com" if shopify else "https://shop.example",
                status=tables.IntegrationStatus.ACTIVE,
                access_token_encrypted=modules.encrypt("shpat_token" if shopify else "ck_1:cs_1"),
            )
            session.add(integration)
            await session.commit()
            integration_id = integration.id
        return Shop(
            api=api,
            integration_id=integration_id,
            platform=platforms.SHOPIFY if shopify else platforms.WOOCOMMERCE,
            sessions=session_factory,
            tables=tables,
            modules=modules,
            monkeypatch=monkeypatch,
        )

    return make


@pytest_asyncio.fixture
async def shopify(connect):
    """A Shopify store with one shirt in three sizes, imported by a sync."""
    shop = await connect("shopify")
    assert await shop.full_sync([shop.item(prices={"S": 10.0, "M": 11.0, "L": 12.0})]) == (1, 2, 0)
    return shop


@pytest_asyncio.fixture
async def woo(connect):
    """A WooCommerce store with one mug without variations, imported by a sync."""
    shop = await connect("woocommerce")
    assert await shop.full_sync([shop.item("77", sku="MUG")]) == (1, 0, 0)
    return shop


NOW = {"S": 20.0, "M": 21.0, "L": 22.0}
LEFT = {(SHIRT, "S"): 20.0, (SHIRT, "L"): 22.0}


class TestAnUnlinkedVariantStaysUnlinked:
    async def test_by_a_full_sync(self, shopify):
        await shopify.unlink("M")

        assert await shopify.full_sync([shopify.item(prices=NOW)]) == (0, 2, 0)

        assert await shopify.links() == LEFT  # the item's other sizes are kept up to date
        assert shopify.skipped == {"unlinked_by_merchant": 1}

    async def test_by_a_chunk_of_a_large_store(self, shopify):
        await shopify.unlink("M")

        assert await shopify.chunk(shopify.item(prices=NOW)) == (0, 2, 0)

        assert await shopify.links() == LEFT
        assert shopify.skipped == {"unlinked_by_merchant": 1}

    async def test_when_the_item_changes_in_the_store(self, shopify):
        await shopify.unlink("M")

        await shopify.webhook(shopify.item(prices=NOW))

        assert await shopify.links() == LEFT

    async def test_when_it_was_unlinked_on_the_stores_page(self, shopify, api):
        link_id = await shopify.link_id("M")

        response = await api.delete(f"/api/v1/integrations/{shopify.id}/links/{link_id}")

        assert response.status_code == 204
        await shopify.full_sync([shopify.item(prices=NOW)])
        assert await shopify.links() == LEFT

    async def test_when_it_is_unlinked_while_a_sync_runs(self, shopify):
        """The sync loaded the store's row before; its second page looks again."""
        other = shopify.item("77", {"one": 5.0}, sku="MUG")

        async def unlink_the_medium():
            link_id = await shopify.link_id("M")
            shirt = (await shopify.product_ids())[0]
            response = await shopify._api.delete(
                f"/api/v1/products/{shirt}/link/{shopify.id}", params={"link_id": str(link_id)}
            )
            assert response.status_code == 200, response.text

        await shopify.full_sync([other], [shopify.item(prices=NOW)], between_pages=unlink_the_medium)

        assert await shopify.links() == {**LEFT, ("77", "one"): 5.0}

    async def test_a_new_size_is_linked_as_before(self, shopify):
        await shopify.unlink("M")

        await shopify.full_sync([shopify.item(prices={**NOW, "XL": 23.0})])

        assert await shopify.links() == {**LEFT, (SHIRT, "XL"): 23.0}
        assert len(await shopify.product_ids()) == 1

    async def test_a_sync_counts_the_item_once(self, shopify, modules):
        await shopify.unlink("M", "L")

        await shopify.full_sync([shopify.item(prices=NOW)])

        assert shopify.skipped == {"unlinked_by_merchant": 1}
        assert modules.handler.describe_skips(shopify.skipped) == (
            "Skipped 1 store product. "
            "unlinked by you, in whole or in part (link it again by hand, or relink the store's products): 1."
        )


class TestAnItemUnlinkedAsAWhole:
    async def test_stays_unlinked_and_no_second_product_is_made(self, shopify):
        """Before, only the SKU kept a sync from making one."""
        await shopify.unlink("S", "M", "L")
        renamed = shopify.item(prices=NOW, sku="TEE")

        assert await shopify.full_sync([renamed]) == (0, 0, 0)

        assert await shopify.links() == {}
        assert len(await shopify.product_ids()) == 1
        assert shopify.skipped == {"unlinked_by_merchant": 1}

    async def test_is_not_brought_back_by_a_new_size(self, shopify):
        await shopify.unlink("S", "M", "L")

        assert await shopify.full_sync([shopify.item(prices={**NOW, "XL": 23.0}, sku="TEE")]) == (0, 0, 0)

        assert await shopify.links() == {}
        assert len(await shopify.product_ids()) == 1

    async def test_a_woocommerce_product_without_variations(self, woo):
        await woo.unlink(None, item_id="77")

        assert await woo.full_sync([woo.item("77", sku="CUP")]) == (0, 0, 0)

        assert await woo.links() == {}
        assert len(await woo.product_ids()) == 1

    async def test_a_woocommerce_link_in_the_form_a_migration_gave_it(self, woo, db, tables):
        """The link of product 77 names 77 as its variant too; a sync looks for the product without a variant."""
        link = (await db.execute(select(tables.ProductIntegrationLink))).scalars().one()
        link.external_variant_id = "77"
        await db.commit()
        await woo.unlink("77", item_id="77")

        assert await woo.full_sync([woo.item("77", sku="CUP")]) == (0, 0, 0)

        assert await woo.links() == {}


class TestLinkedAgain:
    async def test_by_the_merchants_relink_of_the_store(self, shopify):
        """ "Fix Now" says that it links products the merchant unlinked too."""
        await shopify.unlink("M")

        await shopify.full_sync([shopify.item(prices=NOW)], relink=True)

        assert await shopify.links() == {**LEFT, (SHIRT, "M"): 21.0}
        assert (await shopify.status())["unlinked_items"] == []

    async def test_on_the_products_page(self, shopify, api):
        await shopify.unlink("M")
        [item] = (await shopify.status())["unlinked_items"]
        [product_id] = await shopify.product_ids()

        response = await api.post(
            f"/api/v1/integrations/{item['integration_id']}/links",
            json={
                "product_id": str(product_id),
                "external_product_id": item["external_product_id"],
                "external_variant_id": item["external_variant_id"],
            },
        )

        assert response.status_code == 200, response.text
        assert (await shopify.status())["unlinked_items"] == []
        await shopify.full_sync([shopify.item(prices=NOW)])
        assert await shopify.links() == {**LEFT, (SHIRT, "M"): 21.0}

    async def test_and_unlinked_once_more(self, shopify):
        await shopify.unlink("M")
        await shopify.full_sync([shopify.item(prices=NOW)], relink=True)
        await shopify.unlink("M")

        await shopify.full_sync([shopify.item(prices=NOW)])

        assert await shopify.links() == LEFT
        assert len((await shopify.settings())["unlinked_items"]) == 1


class TestALinkTheStoreNoLongerHasTheItemOf:
    """The merchant clears a "Not found in store" row away: that says nothing against the item."""

    async def test_the_item_is_linked_when_the_store_has_it_again(self, shopify):
        without_the_medium = {"S": 20.0, "L": 22.0}
        assert await shopify.full_sync([shopify.item(prices=without_the_medium)]) == (0, 2, 1)

        await shopify.unlink("M")

        assert (await shopify.status())["unlinked_items"] == []
        await shopify.full_sync([shopify.item(prices=NOW)])
        assert await shopify.links() == {**LEFT, (SHIRT, "M"): 21.0}

    async def test_an_older_note_about_it_goes_too(self, shopify):
        """Unlinked, linked again by the relink, and gone from the store since."""
        await shopify.unlink("M")
        await shopify.full_sync([shopify.item(prices=NOW)], relink=True)
        await shopify.full_sync([shopify.item(prices={"S": 20.0, "L": 22.0})])

        await shopify.unlink("M")

        assert (await shopify.status())["unlinked_items"] == []
        assert await shopify.settings() == {"unlinked_items": []}

    async def test_the_settings_are_not_written_for_nothing(self, shopify):
        await shopify.full_sync([shopify.item(prices={"S": 20.0, "L": 22.0})])

        await shopify.unlink("M")

        assert await shopify.settings() == {}


class TestThePageIsTold:
    async def test_which_items_were_unlinked(self, shopify):
        assert (await shopify.status())["unlinked_items"] == []

        await shopify.unlink("M")

        assert (await shopify.status())["unlinked_items"] == [
            {
                "integration_id": str(shopify.id),
                "platform": "shopify",
                "store_url": "widgets.myshopify.com",
                "external_product_id": SHIRT,
                "external_variant_id": "M",
            }
        ]

    async def test_not_those_of_another_product(self, shopify):
        await shopify.settings({"unlinked_items": [[SHIRT, "XS", str(uuid4())]]})

        assert (await shopify.status())["unlinked_items"] == []

    async def test_not_those_of_a_store_that_is_not_connected(self, shopify, db, tables):
        await shopify.unlink("M")
        integration = await db.get(tables.Integration, shopify.id)
        integration.status = tables.IntegrationStatus.DISCONNECTED
        await db.commit()

        assert (await shopify.status())["unlinked_items"] == []


class TestTheStoresSettings:
    async def test_the_other_settings_stay(self, shopify):
        await shopify.settings({"pending_tier": "pro"})

        await shopify.unlink("M")

        [product_id] = await shopify.product_ids()
        assert await shopify.settings() == {
            "pending_tier": "pro",
            "unlinked_items": [[SHIRT, "M", str(product_id)]],
        }

    @pytest.mark.parametrize(
        "stored",
        [
            {},
            {"unlinked_items": "M"},
            {"unlinked_items": [None, "M", [SHIRT], [SHIRT, 5, "p"], [None, "M", "p"], [SHIRT, "M", None]]},
        ],
    )
    async def test_what_is_no_entry_is_not_read(self, shopify, stored):
        """PATCH /integrations/{id} stores any object as the settings."""
        await shopify.settings(stored)

        assert await shopify.full_sync([shopify.item(prices=NOW)]) == (0, 3, 0)
        await shopify.unlink("M")
        await shopify.full_sync([shopify.item(prices=NOW)])

        assert await shopify.links() == LEFT

    async def test_the_oldest_entry_goes_first(self, shopify, modules, monkeypatch):
        monkeypatch.setattr(modules.unlinked, "MAX_UNLINKED_ITEMS", 2)

        await shopify.unlink("S", "M", "L")

        assert [entry[1] for entry in (await shopify.settings())["unlinked_items"]] == ["M", "L"]

    async def test_the_link_is_deleted_before_the_store_is_locked(self, shopify, sqlite):
        """A sync writes the links of a page before the store's row; the other order could deadlock with it."""
        await self._unlink_recorded(shopify, sqlite)
        written = [sql.split(maxsplit=3)[:3] for sql in self.recorded if sql.startswith(("DELETE", "UPDATE"))]

        assert [" ".join(words) for words in written] == [
            "DELETE FROM product_integration_links",
            "UPDATE integrations SET",
        ]

    async def _unlink_recorded(self, shopify, sqlite):
        link_id = await shopify.link_id("M")
        [product_id] = await shopify.product_ids()
        self.recorded = []

        @event.listens_for(sqlite.engine.sync_engine, "before_cursor_execute")
        def _record(conn, cursor, statement, parameters, context, executemany):
            self.recorded.append(statement)

        response = await shopify._api.delete(
            f"/api/v1/products/{product_id}/link/{shopify.id}", params={"link_id": str(link_id)}
        )
        event.remove(sqlite.engine.sync_engine, "before_cursor_execute", _record)
        assert response.status_code == 200, response.text
