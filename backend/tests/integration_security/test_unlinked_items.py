"""
A store item the merchant unlinked stays unlinked (BUG-575, 2026-12-23).

Unlinking one variant of a product deletes its link. The next sync found the item's other variants
linked and linked this one again, and price changes went to it once more; since product webhooks work
(BUG-640), the next change of the item in the store did the same within seconds.

The routes, the services and the database (SQLite) are real; the store is a stand-in for the platform's
client.
"""

import asyncio
import importlib
import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from slowapi.errors import RateLimitExceeded
from sqlalchemy import delete, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import SQLModel, select

from .conftest import BACKEND_URL

pytestmark = pytest.mark.timeout(300)

ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes"
SHIRT = "632910392"
WOO_MUG = "https://shop.example/wp-json/wc/v3/products/77"
NOT_IN_THE_STORE = "Your store does not have this item any more, so it can't be linked."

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
            self._modules.schemas.ExternalProductVariant(
                id=variant, title=variant, price=value, sku=f"{sku}-{variant}" if sku else None
            )
            for variant, value in (prices or {}).items()
        ]
        return self._modules.schemas.ExternalProduct(
            id=item_id, title="Shirt", price=price, sku=sku, variants=variants or None, variants_complete=True
        )

    async def full_sync(self, *pages, between_pages=None, relink=False) -> tuple:
        """
        What the sync worker does; `pages` are lists of items, `between_pages` runs before the second one.
        `relink`: the merchant's, whose start forgets the products they deleted (start_integration_sync).
        """
        remaining = list(pages)
        if relink:
            async with self._sessions() as session:
                await self._modules.unlinked.forget_deleted_products(session, self.id)
                await session.commit()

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

    async def chunk(self, *items, relink=False, twin_skus=()) -> tuple:
        """What a chunk of a large Shopify store's sync does."""
        async with self._sessions() as session:
            handler = self._handler(session, adopt_by_sku=relink, twin_skus=twin_skus)
            integration = await session.get(self._tables.Integration, self.id)
            counts = await handler.upsert_products(integration, list(items))
            await session.commit()
        self.skipped = dict(handler.skipped)
        return counts

    async def webhook(self, item) -> None:
        """What a product webhook does with the product it is about."""
        async with self._sessions() as session:
            await self._modules.sync.SyncService(session).sync_single_product(self.id, item.id, "update", item)

    async def deleted_in_the_store(self, item_id=SHIRT) -> None:
        """What the webhook does with which the store says that it has deleted a product."""
        async with self._sessions() as session:
            await self._modules.sync.SyncService(session).sync_single_product(self.id, item_id, "delete")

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

    async def link_of(self, item_id):
        """The one link that is on to a store product."""
        async with self._sessions() as session:
            rows = (await session.execute(select(self._tables.ProductIntegrationLink))).scalars().all()
        [link] = [
            row
            for row in rows
            if (row.integration_id, row.external_product_id, row.sync_enabled) == (self.id, item_id, True)
        ]
        return link

    async def link_id(self, variant, item_id=SHIRT):
        async with self._sessions() as session:
            rows = (await session.execute(select(self._tables.ProductIntegrationLink))).scalars().all()
        [found] = [
            row.id
            for row in rows
            if (row.integration_id, row.external_product_id, row.external_variant_id) == (self.id, item_id, variant)
        ]
        return found

    async def unlink(self, *variants, item_id=SHIRT, product_id=None) -> None:
        """The merchant clicks Unlink on the product's page, once per variant."""
        for variant in variants:
            if product_id is None:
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

    def answers(self, product) -> list:
        """
        What the store answers from now on when it is asked for one product: an item, None (it has none), what
        its client raises, or a function that gives one of these, run while the store answers. Returns the
        list of the products it is asked for.
        """
        asked = []

        class Store:
            async def fetch_single_product(self, *, store_url, access_token, external_product_id, raise_on_failure):
                assert raise_on_failure  # None would also be a store that could not be asked
                asked.append(external_product_id)
                answer = await product() if callable(product) else product
                if isinstance(answer, Exception):
                    raise answer
                return answer

        self._monkeypatch.setitem(self._modules.sync.SyncService._services, self.platform, Store())
        return asked

    async def link_again(self, variant, item_id=SHIRT) -> httpx.Response:
        """The merchant clicks "Link again" on the page of the one product there is."""
        [product_id] = await self.product_ids()
        return await self._api.post(
            f"/api/v1/integrations/{self.id}/links",
            json={"product_id": str(product_id), "external_product_id": item_id, "external_variant_id": variant},
        )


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


@pytest_asyncio.fixture
async def product(db, tables, user_id):
    """product(sku) -> the id of a product the merchant has added by hand; `link`: to an item of a store."""

    async def product(sku, **link):
        row = tables.Product(user_id=user_id, name=sku, sku=sku, base_price=9, current_price=9)
        db.add(row)
        await db.flush()
        if link:
            db.add(tables.ProductIntegrationLink(product_id=row.id, external_product_id="1", **link))
        await db.commit()
        return row.id

    return product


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
            "unlinked or deleted by you, in whole or in part (link it again by hand, or relink the store's products): 1."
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

    async def test_by_a_relink_without_any_sku(self, woo):
        """A SKU made from a WooCommerce id links nothing. The note says which product it was."""
        items = [woo.item("77", sku="MUG"), woo.item("78", sku=None)]
        await woo.full_sync(items)
        cup = (await woo.link_of("78")).product_id
        await woo.unlink(None, item_id="78", product_id=cup)

        await woo.full_sync(items, relink=True)

        assert (await woo.link_of("78")).product_id == cup
        assert len(await woo.product_ids()) == 2

    async def test_by_a_relink_to_a_product_whose_sku_was_made_up_and_changed(self, woo, db, tables):
        items = [woo.item("77", sku="MUG"), woo.item("78", sku=None)]
        await woo.full_sync(items)
        cup = (await woo.link_of("78")).product_id
        (await db.get(tables.Product, cup)).sku = "CUP"
        await db.commit()
        await woo.unlink(None, item_id="78", product_id=cup)

        await woo.full_sync(items, relink=True)

        assert (await woo.link_of("78")).product_id == cup

    async def test_by_a_relink_after_the_item_got_a_sku_in_the_store(self, woo):
        """The product still has the one a sync made up for the item."""
        mug = woo.item("77", sku="MUG")
        await woo.full_sync([mug, woo.item("78", sku=None)])
        cup = (await woo.link_of("78")).product_id
        await woo.unlink(None, item_id="78", product_id=cup)

        await woo.full_sync([mug, woo.item("78", sku="CUP")], relink=True)

        assert (await woo.link_of("78")).product_id == cup

    async def test_with_its_page_when_no_other_item_can_have_the_sku(self, woo, modules):
        """A later page can fail each time. What waits for the last one is lost then."""
        mug = woo.item("77", sku="MUG")
        await woo.full_sync([mug, woo.item("78", sku=None)])
        cup = (await woo.link_of("78")).product_id
        await woo.unlink(None, item_id="78", product_id=cup)

        async def fail():
            raise modules.handler.SyncError("the store does not answer")

        with pytest.raises(modules.handler.SyncError):
            await woo.full_sync([mug, woo.item("78", sku="CUP")], [], between_pages=fail, relink=True)

        assert (await woo.link_of("78")).product_id == cup

    @pytest.mark.parametrize("pages", [1, 2])
    async def test_but_not_by_a_relink_when_another_item_has_the_products_sku(self, woo, db, tables, pages):
        """The merchant unlinked the wrong item and gave the product the right one's SKU. The wrong one took it."""
        [mug] = await woo.product_ids()
        await woo.unlink(None, item_id="77")
        (await db.get(tables.Product, mug)).sku = "MUG-2"
        await db.commit()
        wrong, right = woo.item("77", sku=None), woo.item("79", sku="MUG-2")

        await woo.full_sync(*([[wrong, right]] if pages == 1 else [[wrong], [right]]), relink=True)

        assert (await woo.link_of("79")).product_id == mug
        assert (await woo.link_of("77")).product_id != mug  # a product of its own
        assert woo.skipped == {}

    async def test_nor_in_a_chunk_of_a_large_store(self, connect, db, tables):
        shop = await connect("shopify")
        wrong, right = shop.item("77", {"one": 5.0}, sku=None), shop.item("79", {"two": 5.0}, sku="MUG")
        await shop.chunk(wrong)
        [mug] = await shop.product_ids()
        await shop.unlink("one", item_id="77")
        (await db.get(tables.Product, mug)).sku = "MUG-two"
        await db.commit()

        await shop.chunk(wrong, relink=True)  # another chunk can have the right one
        assert await shop.links() == {}
        assert shop.skipped == {"unlinked_by_merchant": 1}
        await shop.chunk(wrong, right, relink=True)

        assert (await shop.link_of("79")).product_id == mug
        assert (await shop.link_of("77")).product_id != mug

    async def test_but_in_a_chunk_when_another_size_of_the_item_has_the_products_sku(self, shopify, db, tables):
        [shirt] = await shopify.product_ids()
        await shopify.unlink("S", "M", "L")
        (await db.get(tables.Product, shirt)).sku = "SHIRT-M"
        await db.commit()
        item = shopify.item(prices=NOW)
        item.variants[0].sku = None

        await shopify.chunk(item, relink=True)

        assert {variant for _, variant in await shopify.links()} == {"S", "M", "L"}
        assert await shopify.product_ids() == [shirt]

    @pytest.mark.parametrize("sku", [None, "TEE"])
    async def test_and_when_its_sku_was_made_for_a_size_that_is_not_the_first_now(self, connect, sku):
        shop = await connect("shopify")
        await shop.chunk(shop.item(prices=NOW, sku=None))
        [shirt] = await shop.product_ids()
        await shop.unlink("S", "M", "L")

        await shop.chunk(shop.item(prices={"M": 21.0, "L": 22.0}, sku=sku), relink=True)

        assert {variant for _, variant in await shop.links()} == {"M", "L"}
        assert await shop.product_ids() == [shirt]

    @pytest.mark.parametrize("large", [False, True])
    @pytest.mark.parametrize("sku", [None, "TEE", "tee"])
    async def test_by_a_relink_after_the_item_got_a_new_first_size(self, connect, sku, large):
        """
        BUG-678: no note names the new size, and the relink made a second product for the item. The merchant's has
        the SKU of the size that was the first, or one a sync made from that size's id.
        """
        shop = await connect("shopify")
        await shop.chunk(shop.item(prices=NOW, sku=sku and "TEE"))
        [shirt] = await shop.product_ids()
        await shop.unlink("S", "M", "L")
        item = shop.item(prices={"XS": 19.0, **NOW}, sku=sku)

        await (shop.chunk(item, relink=True) if large else shop.full_sync([item], relink=True))

        assert await shop.product_ids() == [shirt]
        assert {size for _, size in await shop.links()} == {"XS", "S", "M", "L"}
        assert shop.skipped == {}

    @pytest.mark.parametrize("large", [False, True])
    @pytest.mark.parametrize("skus", [(None, None, None, None), ("TEE-XS", "TEE-S", "TEE-M", "TEE-L")])
    async def test_by_a_relink_after_its_options_were_made_again(self, connect, skus, large):
        """Every size has another id than the one the notes name."""
        shop = await connect("shopify")
        await shop.chunk(shop.item(prices=NOW, sku=skus[0] and "TEE"))
        [shirt] = await shop.product_ids()
        await shop.unlink("S", "M", "L")
        item = shop.item(prices={"new-XS": 19.0, "new-S": 20.0, "new-M": 21.0, "new-L": 22.0})
        for variant, sku in zip(item.variants, skus, strict=True):
            variant.sku = sku

        await (shop.chunk(item, relink=True) if large else shop.full_sync([item], relink=True))

        assert await shop.product_ids() == [shirt]
        assert {size for _, size in await shop.links()} == {"new-XS", "new-S", "new-M", "new-L"}
        assert await shop.settings() == {"unlinked_items": []}  # the store has none of those sizes any more

    async def test_by_a_relink_when_a_size_that_was_not_the_first_is_now(self, shopify):
        """Its note names the product, whose SKU is that of the size that was the first."""
        [shirt] = await shopify.product_ids()
        await shopify.unlink("S", "M", "L")

        await shopify.full_sync([shopify.item(prices={"M": 21.0, "S": 20.0, "L": 22.0})], relink=True)

        assert await shopify.product_ids() == [shirt]
        assert {size for _, size in await shopify.links()} == {"S", "M", "L"}

    @pytest_asyncio.fixture
    async def two_products(self, shopify, db, tables, product):
        """The merchant had given the medium size a product of its own, and has unlinked all of the item since."""
        [shirt], medium = await shopify.product_ids(), await product("MEDIUM")
        (await db.get(tables.ProductIntegrationLink, await shopify.link_id("M"))).product_id = medium
        await db.commit()
        await shopify.unlink("S", "L", product_id=shirt)
        await shopify.unlink("M", product_id=medium)
        return shirt, medium

    @pytest.mark.parametrize("sku", [None, "SHIRT"])
    async def test_but_not_by_a_relink_when_the_notes_name_two_products(self, shopify, two_products, sku):
        """Which of the two would get the new size?"""
        await shopify.full_sync([shopify.item(prices={"XS": 19.0, **NOW}, sku=sku)], relink=True)

        assert {size for _, size in await shopify.links()} == {"XS", "S", "M", "L"}
        assert len(await shopify.product_ids()) == 3  # a new one has them all

    async def test_nor_on_the_products_page_then(self, shopify, api, two_products):
        """The sizes were made again: no one can tell which of the new ones is the medium size's product's."""
        shopify.answers(shopify.item(prices={"new-S": 20.0, "new-M": 21.0}))

        response = await api.post(
            f"/api/v1/integrations/{shopify.id}/links",
            json={"product_id": str(two_products[0]), "external_product_id": SHIRT, "external_variant_id": "S"},
        )

        assert (response.status_code, response.json()["detail"]) == (404, NOT_IN_THE_STORE)
        assert await shopify.links() == {}

    @pytest.mark.parametrize("first", ["S", "M"])
    async def test_unless_there_is_one_about_the_first_size(self, shopify, two_products, db, tables, first):
        """Its product gets them all, as before."""
        item = shopify.item(prices={first: 20.0, **NOW}, sku=None)

        await shopify.full_sync([item], relink=True)

        linked = (await db.execute(select(tables.ProductIntegrationLink.product_id))).scalars().all()
        assert linked == [two_products[first == "M"]] * 3

    @pytest.mark.parametrize("sku", [None, "SHIRT"])
    async def test_but_not_a_new_size_when_the_product_has_another_item_of_the_store_now(
        self, shopify, db, tables, sku
    ):
        [shirt] = await shopify.product_ids()
        await shopify.unlink("S", "M", "L")
        db.add(tables.ProductIntegrationLink(product_id=shirt, integration_id=shopify.id, external_product_id="79"))
        await db.commit()
        items = [shopify.item(prices={"XS": 19.0, **NOW}, sku=sku), shopify.item("79", sku=None)]

        await shopify.full_sync(items, relink=True)

        assert (await shopify.link_of("79")).product_id == shirt
        assert len(await shopify.links()) == 5
        assert len(await shopify.product_ids()) == 2

    @pytest.mark.parametrize("sku", ["MY-SHIRT", " "])
    async def test_but_not_a_new_size_when_the_products_sku_is_none_of_the_items(self, shopify, db, tables, sku):
        """The merchant unlinked the item and gave the product another SKU: the two are not the same."""
        [shirt] = await shopify.product_ids()
        await shopify.unlink("S", "M", "L")
        (await db.get(tables.Product, shirt)).sku = sku
        await db.commit()
        item = shopify.item(prices={"XS": 19.0, **NOW})
        item.variants[-1].sku = None

        await shopify.full_sync([item], relink=True)

        assert len(await shopify.links()) == 4
        assert len(await shopify.product_ids()) == 2

    @pytest.mark.parametrize("pages", [1, 2])
    async def test_but_not_a_new_size_when_another_item_has_the_products_sku(self, shopify, pages):
        """As for an item without a SKU: the one with the very SKU of the product comes first."""
        [shirt] = await shopify.product_ids()
        await shopify.unlink("S", "M", "L")
        item, other = shopify.item(prices={"XS": 19.0, **NOW}), shopify.item("79", {"S": 20.0})

        await shopify.full_sync(*([[item, other]] if pages == 1 else [[item], [other]]), relink=True)

        assert (await shopify.link_of("79")).product_id == shirt
        assert len(await shopify.links()) == 5
        assert len(await shopify.product_ids()) == 2

    @pytest.mark.parametrize("pages", [1, 2])
    @pytest.mark.parametrize("sku", [None, "SHIRT"])
    async def test_but_not_a_new_size_when_another_item_was_unlinked_from_the_product_too(
        self, shopify, db, tables, sku, pages
    ):
        """That one's note is about the very item. It gets the product as before, whichever of the two comes first."""
        [shirt] = await shopify.product_ids()
        await shopify.unlink("S", "M", "L")
        db.add(tables.ProductIntegrationLink(product_id=shirt, integration_id=shopify.id, external_product_id="79"))
        await db.commit()
        await shopify.unlink(None, item_id="79", product_id=shirt)
        item, other = shopify.item(prices={"XS": 19.0, **NOW}, sku=sku), shopify.item("79", sku=None)

        await shopify.full_sync(*([[item, other]] if pages == 1 else [[item], [other]]), relink=True)

        assert (await shopify.link_of("79")).product_id == shirt
        assert len(await shopify.links()) == 5
        assert len(await shopify.product_ids()) == 2

    @pytest.mark.parametrize("large", [False, True])
    @pytest.mark.parametrize("sku", [None, "Shirt-S"])
    async def test_but_not_when_a_later_item_has_the_very_sku_of_the_product(self, shopify, sku, large):
        """That item is its own, and the one with the note gets a new one."""
        [shirt] = await shopify.product_ids()
        await shopify.unlink("S", "M", "L")
        item, very = shopify.item(prices=NOW, sku=None), shopify.item("79", {"S": 20.0})
        item.variants[0].sku = sku

        if large:
            twins = ["SHIRT-S", "Shirt-S"]
            await shopify.chunk(item, relink=True, twin_skus=twins)
            await shopify.chunk(very, relink=True, twin_skus=twins)
        else:
            await shopify.full_sync([item], [very], relink=True)

        assert (await shopify.link_of("79")).product_id == shirt
        assert len(await shopify.links()) == 4
        assert len(await shopify.product_ids()) == 2

    @pytest.mark.parametrize("large", [False, True])
    async def test_but_not_a_new_size_when_the_product_is_linked_to_another_store(self, connect, db, tables, large):
        """The owner's rule, as below. The next sync leaves the item out too, although no note names a size it has."""
        shop, other = await connect("shopify"), await connect("woocommerce")
        await shop.chunk(shop.item(prices=NOW, sku=None))
        [shirt] = await shop.product_ids()
        await shop.unlink("S", "M", "L")
        db.add(tables.ProductIntegrationLink(product_id=shirt, integration_id=other.id, external_product_id="1"))
        await db.commit()
        item = shop.item(prices={"new-S": 20.0, "new-M": 21.0}, sku=None)

        await (shop.chunk(item, relink=True) if large else shop.full_sync([item], relink=True))
        assert shop.skipped == {"sku_linked_to_another_store": 1}
        await (shop.chunk(item) if large else shop.full_sync([item]))

        assert await shop.links() == {}
        assert await shop.product_ids() == [shirt]

    async def test_but_not_by_a_relink_when_the_sku_says_otherwise(self, woo, db, tables):
        """The merchant unlinked the item and gave the product another SKU: the two are not the same."""
        [mug] = await woo.product_ids()
        await woo.unlink(None, item_id="77")
        (await db.get(tables.Product, mug)).sku = "MY-MUG"
        await db.commit()

        await woo.full_sync([woo.item("77", sku="MUG")], relink=True)

        assert (await woo.link_of("77")).product_id != mug

    async def test_but_not_by_a_relink_when_the_product_has_another_item_of_the_store_now(self, woo, db, tables):
        [mug] = await woo.product_ids()
        await woo.unlink(None, item_id="77")
        db.add(tables.ProductIntegrationLink(product_id=mug, integration_id=woo.id, external_product_id="79"))
        await db.commit()

        await woo.full_sync([woo.item("77", sku=None), woo.item("79", sku=None)], relink=True)

        assert (await woo.link_of("79")).product_id == mug
        assert (await woo.link_of("77")).product_id != mug  # a product of its own: nothing else would bring it in
        assert len(await woo.product_ids()) == 2

    async def test_but_not_by_a_relink_when_the_product_is_linked_to_another_store(self, woo, connect, db, tables):
        """The owner's rule. The product's page can still link it."""
        [mug] = await woo.product_ids()
        await woo.unlink(None, item_id="77")
        other = await connect("shopify")
        db.add(tables.ProductIntegrationLink(product_id=mug, integration_id=other.id, external_product_id="1"))
        await db.commit()

        await woo.full_sync([woo.item("77", sku=None)], relink=True)

        assert await woo.links() == {}
        assert woo.skipped == {"sku_linked_to_another_store": 1}

    @pytest.mark.parametrize("noted", ["another merchant's product", "no id"])
    async def test_but_not_to_a_product_that_is_not_the_merchants(self, woo, db, tables, user_id, noted):
        """PATCH /integrations/{id} stores any settings."""
        theirs = tables.Product(user_id=uuid4(), name="Theirs", sku="X", base_price=9, current_price=9)
        db.add(theirs)
        await db.commit()
        await woo.settings({"unlinked_items": [["78", None, noted if noted == "no id" else str(theirs.id)]]})

        await woo.full_sync([woo.item("77", sku="MUG"), woo.item("78", sku=None)], relink=True)

        product = await db.get(tables.Product, (await woo.link_of("78")).product_id)
        assert product.user_id == user_id

    async def test_on_the_products_page(self, shopify, api):
        await shopify.unlink("M")
        [item] = (await shopify.status())["unlinked_items"]
        [product_id] = await shopify.product_ids()
        shopify.answers(shopify.item(prices=NOW))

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

    async def test_on_the_products_page_when_a_relink_left_it_out(self, shopify, api):
        """
        A chunk cannot tell whether another item has the product's SKU. The store has none of the sizes the notes
        name any more, but without them the next sync made a second product, and the page had nothing to offer.
        """
        [shirt] = await shopify.product_ids()
        await shopify.unlink("S", "M", "L")
        item = shopify.item(prices={"new-S": 20.0, "new-M": 21.0}, sku=None)
        shopify.answers(item)

        await shopify.chunk(item, relink=True)
        assert shopify.skipped == {"unlinked_by_merchant": 1}
        await shopify.chunk(item)
        assert await shopify.links() == {}
        [noted, *_] = (await shopify.status())["unlinked_items"]
        response = await api.post(
            f"/api/v1/integrations/{shopify.id}/links",
            json={
                "product_id": str(shirt),
                "external_product_id": noted["external_product_id"],
                "external_variant_id": noted["external_variant_id"],
            },
        )

        assert response.status_code == 200, response.text
        await shopify.chunk(item)
        assert await shopify.links() == {(SHIRT, "new-S"): 20.0, (SHIRT, "new-M"): 21.0}
        assert await shopify.product_ids() == [shirt]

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


class TestARelinkAndASkuWrittenAnotherWay:
    """
    A push refuses a product whose SKU the store has in other letters ("shirt" and "SHIRT"): the
    merchant's relink has to link the two then.
    """

    async def test_links_the_merchants_product(self, connect, product):
        shop = await connect("woocommerce")
        mug = await product(" mug-1 ")

        await shop.full_sync([shop.item("77", sku="MUG-1")], relink=True)

        assert await shop.product_ids() == [mug]
        assert await shop.links() == {("77", None): 10.0}

    async def test_takes_the_very_same_sku_first(self, connect, product):
        shop = await connect("woocommerce")
        await product("mug-1")
        mug = await product("MUG-1")

        await shop.full_sync([shop.item("77", sku="MUG-1")], relink=True)

        assert (await shop.link_of("77")).product_id == mug

    async def test_gives_it_to_the_item_with_the_very_same_sku(self, connect, product):
        shop = await connect("woocommerce")
        mug = await product("mug-1")

        await shop.full_sync([shop.item("77", sku="MUG-1"), shop.item("79", sku="mug-1")], relink=True)

        assert (await shop.link_of("79")).product_id == mug
        assert (await shop.link_of("77")).product_id != mug

    async def test_blanks_alone_are_no_sku(self, connect, product):
        shop = await connect("woocommerce")
        blank = await product("")

        await shop.full_sync([shop.item("77", sku=" ")], relink=True)

        assert (await shop.link_of("77")).product_id != blank

    async def test_does_not_guess_between_two(self, connect, product):
        shop = await connect("woocommerce")
        ours = {await product("mug-1"), await product("Mug-1")}

        await shop.full_sync([shop.item("77", sku="MUG-1")], relink=True)

        assert (await shop.link_of("77")).product_id not in ours

    async def test_does_not_take_a_product_that_is_linked(self, connect, product):
        shop = await connect("woocommerce")
        other = await connect("shopify")
        mug = await product("mug-1", integration_id=other.id)

        await shop.full_sync([shop.item("77", sku="MUG-1")], relink=True)

        assert (await shop.link_of("77")).product_id != mug

    async def test_a_link_that_is_off_does_not_count(self, connect, product):
        shop = await connect("woocommerce")
        other = await connect("shopify")
        mug = await product("mug-1", integration_id=other.id, sync_enabled=False)

        await shop.full_sync([shop.item("77", sku="MUG-1")], relink=True)

        assert (await shop.link_of("77")).product_id == mug

    async def test_is_nothing_to_another_merchants_product(self, connect, product, db, tables):
        shop = await connect("woocommerce")
        theirs = await product("mug-1")
        (await db.get(tables.Product, theirs)).user_id = uuid4()
        await db.commit()

        await shop.full_sync([shop.item("77", sku="MUG-1")], relink=True)

        assert (await shop.link_of("77")).product_id != theirs


async def bring_in(shop, way, *items) -> None:
    """A store's items come in by a sync, or by their webhooks, without the merchant's relink."""
    if way == "one page":
        await shop.full_sync(list(items))
    elif way == "two pages":
        await shop.full_sync(*([item] for item in items))
    elif way == "one chunk":
        await shop.chunk(*items)
    else:
        for item in items:
            await (shop.chunk(item) if way == "two chunks" else shop.webhook(item))


class TestAnyOtherSyncAndASkuWrittenAnotherWay:
    """
    BUG-676: the item was imported as a second product, and the merchant's relink found it linked then. It is
    left out now, as one with the very same SKU is, and the relink links it.
    """

    @pytest.mark.parametrize("way", ["one page", "one chunk", "webhook"])
    @pytest.mark.parametrize(("ours", "theirs"), [("mug-1", "MUG-1"), ("MUG-1", " Mug-1 "), (" mug-1", "mug-1")])
    async def test_leaves_the_item_to_the_relink(self, connect, product, way, ours, theirs):
        shop = await connect("woocommerce")
        mug = await product(ours)
        item = shop.item("77", sku=theirs)

        await bring_in(shop, way, item)

        assert await shop.product_ids() == [mug]
        assert await shop.links() == {}

        await shop.full_sync([item], relink=True)

        assert (await shop.link_of("77")).product_id == mug
        assert await shop.product_ids() == [mug]

    async def test_on_a_later_page_too(self, connect, product):
        """The SKUs in use are read for each page."""
        shop = await connect("woocommerce")
        await product("mug-1")

        await shop.full_sync([shop.item("76", sku="CUP")], [shop.item("77", sku="MUG-1")])

        assert set(await shop.links()) == {("76", None)}
        assert shop.skipped == {"sku_taken": 1}

    @pytest.mark.parametrize("odd", [78, "\0-1", "\ud83d-1"], ids=["a number", "NUL", "half a surrogate pair"])
    async def test_an_odd_sku_keeps_no_other_item_out(self, connect, sqlite, odd):
        """One a plugin of the store sends as a number, and two that PostgreSQL refuses with the whole query."""

        @event.listens_for(sqlite.engine.sync_engine, "before_cursor_execute")
        def as_postgresql(_connection, _cursor, _statement, parameters, *_):
            for value in parameters:
                if isinstance(value, str) and "\0" in value.encode().decode():  # encode() refuses the other one
                    raise ValueError("invalid byte sequence")

        shop = await connect("woocommerce")

        await shop.chunk(shop.item("77", sku="MUG-1"), shop.item("78", sku=odd), shop.item("79", sku="CUP"))

        assert {("77", None), ("79", None)} <= set(await shop.links())

    async def test_says_what_helps(self, connect, product, modules):
        shop = await connect("shopify")
        await product("tee-ONE")

        assert await shop.full_sync([shop.item("77", {"one": 5.0, "two": 6.0}, sku="TEE")]) == (0, 0, 0)

        assert shop.skipped == {"sku_taken": 1}
        assert modules.handler.describe_skips(shop.skipped) == (
            "Skipped 1 store product. SKU already used by another product of yours, perhaps with other capitals or "
            "with spaces around it (link the two by hand, or relink the store's products): 1."
        )

    @pytest.mark.parametrize("way", ["one page", "one chunk", "webhook"])
    async def test_leaves_out_an_item_the_store_deleted_and_made_again(self, woo, way):
        [mug] = await woo.product_ids()
        await woo.deleted_in_the_store("77")
        again = woo.item("78", sku="mug")

        await bring_in(woo, way, again)

        assert await woo.product_ids() == [mug]
        assert await woo.links() == {}

        await woo.full_sync([again], relink=True)

        assert (await woo.link_of("78")).product_id == mug

    @pytest.mark.parametrize("way", ["one page", "two pages", "one chunk", "two chunks", "webhooks"])
    @pytest.mark.parametrize("skus", [("mug-1", "MUG-1"), ("MUG-1", "mug-1 ")])
    async def test_two_items_of_the_store_stay_two_products(self, connect, way, skus):
        shop = await connect("woocommerce")
        items = [shop.item("77", sku=skus[0]), shop.item("79", sku=skus[1])]

        for _ in range(2):
            await bring_in(shop, way, *items)

            assert (await shop.link_of("77")).product_id != (await shop.link_of("79")).product_id
            assert len(await shop.product_ids()) == 2
            assert shop.skipped == {}

    @pytest.mark.parametrize("way", ["one page", "one chunk", "webhook"])
    async def test_a_product_of_another_store_keeps_out_of_it(self, connect, product, way):
        """A new product for the item, as before: nothing could link it to the one the other store has."""
        shop = await connect("woocommerce")
        other = await connect("shopify")
        mug = await product("mug-1", integration_id=other.id)

        await bring_in(shop, way, shop.item("77", sku="MUG-1"))

        assert (await shop.link_of("77")).product_id != mug

    @pytest.mark.parametrize("way", ["one page", "one chunk", "webhook"])
    async def test_does_not_guess_between_two(self, connect, product, way):
        """The relink would link neither."""
        shop = await connect("woocommerce")
        ours = {await product("mug-1"), await product("Mug-1")}

        await bring_in(shop, way, shop.item("77", sku="MUG-1"))

        assert (await shop.link_of("77")).product_id not in ours

    @pytest.mark.parametrize("way", ["one page", "one chunk", "webhook"])
    async def test_is_nothing_to_another_merchants_product(self, connect, product, db, tables, way):
        shop = await connect("woocommerce")
        theirs = await product("mug-1")
        (await db.get(tables.Product, theirs)).user_id = uuid4()
        await db.commit()

        await bring_in(shop, way, shop.item("77", sku="MUG-1"))

        assert (await shop.link_of("77")).product_id != theirs

    @pytest.mark.parametrize("way", ["one page", "one chunk", "webhook"])
    async def test_does_not_concern_an_item_without_a_sku(self, connect, product, way):
        """The one a sync makes for it, "WOOCOMMERCE-77", is not one of the store's."""
        shop = await connect("woocommerce")
        mug = await product("woocommerce-77")

        await bring_in(shop, way, shop.item("77", sku=None))

        assert (await shop.link_of("77")).product_id != mug

    async def test_costs_one_query_for_a_page_however_many_of_its_items_are_new(self, connect, sqlite):
        """
        The first import of a store makes thousands of products, and each query takes its time. An item without a
        SKU has none that could be written in another way: the two pages differ in this query only.
        """
        shop = await connect("woocommerce")
        with_skus = [shop.item(f"1{n}", sku=f"SKU-{n}") for n in range(30)]
        without = [shop.item(f"2{n}", sku=None) for n in range(30)]
        sent = []
        event.listen(sqlite.engine.sync_engine, "before_cursor_execute", lambda *args: sent.append(args[2]))

        async def statements_for(items) -> int:
            sent.clear()
            await shop.chunk(*items)
            return len(sent)

        assert await statements_for(with_skus) == await statements_for(without) + 1
        assert len(await shop.product_ids()) == 60
        assert await statements_for(with_skus) == await statements_for(without)  # none of them is new now


class TestThePageIsTold:
    @pytest.mark.parametrize("state", ["active", "error", "paused", "disconnected"])
    async def test_how_the_store_of_a_link_is_connected(self, shopify, db, tables, state):
        """A paused or disconnected store keeps its links: they say nothing about what is synced."""
        (await db.get(tables.Integration, shopify.id)).status = tables.IntegrationStatus(state)
        await db.commit()

        status = await shopify.status()

        assert {(link["integration_status"], link["status"]) for link in status["links"]} == {(state, "active")}
        assert len(status["links"]) == 3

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


class TestAnItemLinkedByHand:
    """
    BUG-674: its link had no price until the next sync, and a product with several links takes no new
    price while the price of one is not known. So the store is asked for the item before it is linked.
    """

    async def test_has_the_price_of_its_variant_at_once(self, shopify, db, tables):
        await shopify.unlink("M")
        [product_id] = await shopify.product_ids()
        item = shopify.item(prices=NOW, sku="TEE")
        item.title, item.variants[1].compare_at_price = "Tee", 25.0
        asked, before = shopify.answers(item), datetime.now(UTC)

        response = await shopify.link_again("M")

        assert (response.status_code, asked) == (200, [SHIRT])
        assert response.json()["external_price"] == 21.0
        # Everything else is left to the next sync
        assert await shopify.links() == {(SHIRT, "S"): 10.0, (SHIRT, "M"): 21.0, (SHIRT, "L"): 12.0}
        link = await db.get(tables.ProductIntegrationLink, await shopify.link_id("M"))
        assert (link.external_compare_at_price, link.sync_enabled) == (25.0, True)
        assert before <= link.last_price_pull_at <= datetime.now(UTC)
        product = await db.get(tables.Product, product_id)
        assert (product.name, product.sku, product.current_price) == ("Shirt", "SHIRT-S", 10)

    async def test_does_not_keep_a_new_price_from_the_product(self, connect):
        shop = await connect("shopify")
        item = shop.item(prices={"S": 10.0, "M": 10.0})
        await shop.full_sync([item])
        await shop.unlink("M")
        shop.answers(item)

        await shop.link_again("M")

        push = importlib.import_module("services.pricing.ecommerce_push_service")
        prices = (await shop.links()).values()
        assert (len(prices), push.one_price_refusal(prices)) == (2, None)

    @pytest.mark.parametrize(
        "variant", [None, "", "77"], ids=["as a sync links it", "an empty text", "as a migration wrote it"]
    )
    async def test_in_woocommerce(self, woo, variant):
        await woo.unlink(None, item_id="77")
        asked = woo.answers(woo.item("77", price=12.5))

        response = await woo.link_again(variant, "77")

        assert response.status_code == 200, response.text
        assert asked == ["77"]
        assert await woo.links() == {("77", None): 12.5}

    async def test_a_woocommerce_variation_is_read_at_its_own_address(self, woo, network):
        network.resolve("shop.example")
        variation = {"id": 88, "price": "25", "regular_price": "30", "sale_price": "25"}
        network.answer("GET", f"{WOO_MUG}/variations/88", httpx.Response(200, json=variation))

        response = await woo.link_again("88", "77")

        assert response.status_code == 200, response.text
        assert (response.json()["external_price"], response.json()["external_compare_at_price"]) == (25.0, 30.0)

    @pytest.mark.parametrize(
        "answer",
        [
            httpx.Response(429),
            httpx.Response(503),
            httpx.Response(401),
            httpx.Response(200, html="<html></html>"),
            httpx.ConnectError("no answer"),
        ],
        ids=["busy", "broken", "refuses the keys", "cannot be read", "down"],
    )
    async def test_has_no_price_when_the_store_cannot_be_asked(self, woo, network, answer):
        await woo.unlink(None, item_id="77")
        network.resolve("shop.example")
        network.answer("GET", WOO_MUG, answer)

        await self._assert_linked_without_a_price(woo, None, "77")

    @pytest.mark.parametrize("why", ["the circuit is open", "no new token now", "no answer in time"])
    async def test_nor_when_its_client_gives_up(self, shopify, modules, monkeypatch, why):
        await shopify.unlink("M")
        if why == "no new token now":
            unavailable = importlib.import_module("services.integration.token_manager").TokenRefreshUnavailableError
            monkeypatch.setattr(modules.sync, "get_access_token", AsyncMock(side_effect=unavailable("a store")))
        elif why == "no answer in time":
            monkeypatch.setattr(modules.sync.SyncService, "ITEM_TIMEOUT_SECONDS", 0.01)
        shopify.answers(modules.sync.CircuitOpenError("open") if "circuit" in why else asyncio.Event().wait)

        await self._assert_linked_without_a_price(shopify, "M", SHIRT)

    async def test_nor_when_the_saved_credentials_cannot_be_read(self, shopify, db, tables):
        await shopify.unlink("M")
        store = await db.get(tables.Integration, shopify.id)
        store.access_token_encrypted = b"written with another key"
        await db.commit()
        asked = shopify.answers(shopify.item(prices=NOW))

        await self._assert_linked_without_a_price(shopify, "M", SHIRT)

        await db.refresh(store)
        assert (asked, store.status) == ([], tables.IntegrationStatus.ERROR)  # as one to reconnect

    @pytest.mark.parametrize("state", ["error", "paused", "disconnected"])
    async def test_nor_is_a_store_asked_that_is_not_active(self, shopify, db, tables, state):
        await shopify.unlink("M")
        (await db.get(tables.Integration, shopify.id)).status = tables.IntegrationStatus(state)
        await db.commit()
        asked = shopify.answers(shopify.item(prices=NOW))

        await self._assert_linked_without_a_price(shopify, "M", SHIRT)

        assert asked == []

    @staticmethod
    async def _assert_linked_without_a_price(shop, variant, item_id):
        response = await shop.link_again(variant, item_id)

        assert response.status_code == 200, response.text
        assert (response.json()["external_price"], response.json()["last_price_pull_at"]) == (None, None)
        assert (await shop.links())[item_id, variant] is None

    async def test_is_refused_and_forgotten_when_shopify_has_deleted_it(self, shopify):
        """Its row would stay on the product's page for good."""
        await shopify.unlink("M")
        other = ["77", "one", str(uuid4())]
        await shopify.settings({"unlinked_items": [*(await shopify.settings())["unlinked_items"], other]})
        shopify.answers(None)

        response = await shopify.link_again("M")

        assert (response.status_code, response.json()["detail"]) == (404, NOT_IN_THE_STORE)
        assert (SHIRT, "M") not in await shopify.links()
        assert await shopify.settings() == {"unlinked_items": [other]}

    async def test_so_is_a_size_the_item_no_longer_has(self, shopify):
        await shopify.unlink("M", "L")
        shopify.answers(shopify.item(prices={"S": 20.0, "L": 22.0}))

        response = await shopify.link_again("M")

        assert (response.status_code, response.json()["detail"]) == (404, NOT_IN_THE_STORE)
        assert await shopify.links() == {(SHIRT, "S"): 10.0}
        assert [variant for _, variant, _ in (await shopify.settings())["unlinked_items"]] == ["L"]

    async def test_so_is_one_whose_item_has_another_size_to_link_again(self, shopify):
        await shopify.unlink("S", "M", "L")
        shopify.answers(shopify.item(prices={"new-S": 20.0, "L": 22.0}))

        response = await shopify.link_again("M")

        assert (response.status_code, response.json()["detail"]) == (404, NOT_IN_THE_STORE)
        assert await shopify.links() == {}
        assert [variant for _, variant, _ in (await shopify.settings())["unlinked_items"]] == ["S", "L"]

    async def test_so_is_one_whose_item_has_a_size_that_is_linked(self, shopify):
        """The next sync gives the new sizes to the product of that one."""
        await shopify.unlink("M", "L")
        item = shopify.item(prices={"new-M": 21.0})
        shopify.answers(item)

        response = await shopify.link_again("M")

        assert (response.status_code, response.json()["detail"]) == (404, NOT_IN_THE_STORE)
        assert await shopify.links() == {(SHIRT, "S"): 10.0}
        await shopify.chunk(item)
        assert (SHIRT, "new-M") in await shopify.links()

    async def test_has_the_new_sizes_when_the_store_made_all_of_them_again(self, shopify, db, tables):
        """
        BUG-1173: each was refused and its note forgotten. When the last was gone, nothing said any more which
        product the item belongs to, and the next sync made a second one.
        """
        [shirt] = await shopify.product_ids()
        await shopify.unlink("S", "M", "L")
        other = ["77", "one", str(uuid4())]
        await shopify.settings({"unlinked_items": [*(await shopify.settings())["unlinked_items"], other]})
        item = shopify.item(prices={"new-S": 20.0, "new-M": 21.0}, sku="TEE")
        item.variants[1].compare_at_price = 25.0
        shopify.answers(item)

        response = await shopify.link_again("M")

        assert response.status_code == 200, response.text
        answer = response.json()
        assert (answer["external_variant_id"], answer["external_price"]) == ("new-S", 20.0)
        assert answer["last_price_pull_at"] is not None
        assert await shopify.links() == {(SHIRT, "new-S"): 20.0, (SHIRT, "new-M"): 21.0}
        assert await shopify.settings() == {"unlinked_items": [other]}
        link = await db.get(tables.ProductIntegrationLink, await shopify.link_id("new-M"))
        assert (link.product_id, link.external_compare_at_price) == (shirt, 25.0)
        await db.commit()

        await shopify.full_sync([item])
        assert await shopify.product_ids() == [shirt]

    async def test_but_not_for_a_size_the_merchant_did_not_unlink(self, shopify):
        """The page offers no such one. Any other id is no word of theirs about the item."""
        await shopify.unlink("S", "M", "L")
        noted = await shopify.settings()
        shopify.answers(shopify.item(prices={"new-S": 20.0}))

        response = await shopify.link_again("XL")

        assert (response.status_code, response.json()["detail"]) == (404, NOT_IN_THE_STORE)
        assert (await shopify.links(), await shopify.settings()) == ({}, noted)

    async def test_and_is_refused_when_a_sync_links_its_new_sizes_at_the_same_moment(
        self, shopify, modules, tables, monkeypatch
    ):
        await shopify.unlink("S", "M", "L")
        noted = await shopify.settings()
        shopify.answers(shopify.item(prices={"new-S": 20.0, "new-M": 21.0}))
        look = modules.links._store_to_link

        async def linked_after_the_second_look(db, user_id, store_id, product_id, item, *, lock=False):
            store = await look(db, user_id, store_id, product_id, item, lock=lock)
            if lock:
                ids = {"external_product_id": item[0], "external_variant_id": "new-M"}
                db.add(tables.ProductIntegrationLink(product_id=product_id, integration_id=store_id, **ids))
                await db.flush()
            return store

        monkeypatch.setattr(modules.links, "_store_to_link", linked_after_the_second_look)
        response = await shopify.link_again("M")

        refusal = "This external product variant is already linked"
        assert (response.status_code, response.json()["detail"]) == (400, refusal)
        assert await shopify.settings() == noted

    async def test_but_not_a_size_that_the_answer_may_lack(self, shopify):
        await shopify.unlink("M")
        noted = await shopify.settings()
        item = shopify.item(prices={"S": 20.0, "L": 22.0})
        item.variants_complete = False
        shopify.answers(item)

        await self._assert_linked_without_a_price(shopify, "M", SHIRT)

        assert await shopify.settings() == noted

    async def test_is_refused_but_not_forgotten_when_it_is_gone_from_woocommerce(self, woo):
        """The merchant can take it out of the store's trash again."""
        await woo.unlink(None, item_id="77")
        noted = await woo.settings()
        woo.answers(None)

        response = await woo.link_again(None, "77")

        assert (response.status_code, response.json()["detail"]) == (404, NOT_IN_THE_STORE)
        assert (await woo.links(), await woo.settings()) == ({}, noted)

    @pytest.mark.parametrize("item", [("gid://shopify/Product/77", None), ("77", "88/../../../orders/5")])
    async def test_is_refused_when_its_id_is_not_one_a_store_gives(self, woo, item):
        asked = woo.answers(woo.item("77"))
        item_id, variant = item

        response = await woo.link_again(variant, item_id)

        assert (response.status_code, response.json()["detail"], asked) == (404, NOT_IN_THE_STORE, [])

    @pytest.mark.parametrize("gone", ["Product", "Integration"])
    async def test_is_refused_when_product_or_store_is_deleted_while_the_store_answers(self, shopify, db, tables, gone):
        await shopify.unlink("M")
        [product_id] = await shopify.product_ids()

        async def deleted_meanwhile():
            table = getattr(tables, gone)
            await db.execute(delete(table).where(table.id == (product_id if gone == "Product" else shopify.id)))
            await db.commit()
            return shopify.item(prices=NOW)

        shopify.answers(deleted_meanwhile)
        response = await shopify.link_again("M")

        assert (response.status_code, response.json()["detail"]) == (404, f"{gone} not found")
        assert (SHIRT, "M") not in await shopify.links()

    async def test_is_refused_when_a_sync_links_it_while_the_store_answers(self, shopify):
        await shopify.unlink("M")
        item = shopify.item(prices=NOW)

        async def linked_meanwhile():
            await shopify.full_sync([item], relink=True)
            return item

        shopify.answers(linked_meanwhile)
        response = await shopify.link_again("M")

        refusal = "This external product variant is already linked"
        assert (response.status_code, response.json()["detail"]) == (400, refusal)
        assert await shopify.link_id("M")  # one link, not two

    @pytest.mark.parametrize(("linked", "asked_for"), [(None, "77"), (None, ""), ("77", None), ("77", "")])
    async def test_is_not_linked_twice_in_the_two_forms(self, woo, db, tables, linked, asked_for):
        link = (await db.execute(select(tables.ProductIntegrationLink))).scalars().one()
        link.external_variant_id = linked
        await db.commit()
        asked = woo.answers(woo.item("77"))

        response = await woo.link_again(asked_for, "77")

        assert (response.status_code, asked) == (400, [])
        assert await woo.links() == {("77", linked): 10.0}

    @pytest.mark.parametrize("theirs", ["Product", "Integration"])
    async def test_no_store_is_asked_for_another_merchants_product_or_store(self, shopify, db, tables, theirs):
        await shopify.unlink("M")
        [product_id] = await shopify.product_ids()
        row = await db.get(getattr(tables, theirs), product_id if theirs == "Product" else shopify.id)
        row.user_id = uuid4()
        await db.commit()
        asked = shopify.answers(shopify.item(prices=NOW))

        response = await shopify.link_again("M")

        assert (response.status_code, response.json()["detail"], asked) == (404, f"{theirs} not found", [])

    @pytest.mark.parametrize(
        ("error", "status"),
        [(None, 400), ("40P01", 400), ("57P01", 500)],
        ids=["linked", "a deadlock with it", "another error"],
    )
    async def test_is_refused_when_a_sync_links_it_at_the_same_moment(
        self, shopify, modules, tables, monkeypatch, error, status
    ):
        """After the second look, and before its link is stored."""
        await shopify.unlink("M")
        shopify.answers(shopify.item(prices=NOW))
        look = modules.links._store_to_link

        async def linked_after_the_second_look(db, user_id, store_id, product_id, item, *, lock=False):
            store = await look(db, user_id, store_id, product_id, item, lock=lock)
            if lock and error:
                failed = DBAPIError("COMMIT", {}, SimpleNamespace(sqlstate=error))
                monkeypatch.setattr(db, "commit", AsyncMock(side_effect=failed))
            elif lock:
                ids = {"external_product_id": item[0], "external_variant_id": item[1]}
                db.add(tables.ProductIntegrationLink(product_id=product_id, integration_id=store_id, **ids))
                await db.flush()
            return store

        monkeypatch.setattr(modules.links, "_store_to_link", linked_after_the_second_look)
        response = await shopify.link_again("M")

        assert response.status_code == status
        if status == 400:
            assert response.json()["detail"] == "This external product variant is already linked"

    async def test_product_and_store_are_locked_while_it_is_linked(self, shopify, sqlite):
        """
        SQLite has no row locks: this reads the statements as Postgres gets them. The first one makes two requests
        for the item wait for each other. The others keep product and store from being deleted. They are what
        inserting a link takes itself, so no sync waits for more than that: one that has linked the same item, and
        then changes the store's row, would wait for this request, and this request for its link.
        """
        await shopify.unlink("M")
        shopify.answers(shopify.item(prices=NOW))
        locks = []

        def remember(_connection, statement, _multiparams, _params, _options):
            sql = " ".join(str(statement.compile(dialect=postgresql.dialect())).split())
            if " FOR " in sql:
                locks.append((sql.partition(" FROM ")[2].split()[0], sql.partition(" FOR ")[2]))
            elif "pg_advisory_xact_lock" in sql:
                locks.append("the item")

        event.listen(sqlite.engine.sync_engine, "before_execute", remember)
        try:
            assert (await shopify.link_again("M")).status_code == 200
        finally:
            event.remove(sqlite.engine.sync_engine, "before_execute", remember)

        assert locks == ["the item", ("products", "KEY SHARE"), ("integrations", "KEY SHARE")]


class TestADeletedProduct:
    """BUG-657: the next sync imported a product the merchant had deleted here again, as a new one."""

    @pytest_asyncio.fixture
    async def delete(self, sqlite, session_factory, user_id):
        service = importlib.import_module("services.products.product_service").ProductService
        related = importlib.import_module("services.products.cascade_delete").PRODUCT_DEPENDENCIES
        models = [importlib.import_module("models.alert").AlertConfiguration, *(model for model, _, _ in related)]
        async with sqlite.engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all, tables=[model.__table__ for model in models])

        async def delete(product_id, sessions=session_factory):
            async with sessions() as session:
                assert await service(session).delete(product_id, user_id)

        return delete

    async def test_is_not_imported_again(self, shopify, delete):
        await delete(*await shopify.product_ids())

        assert await shopify.full_sync([shopify.item(prices=NOW)]) == (0, 0, 0)
        assert shopify.skipped == {"unlinked_by_merchant": 1}
        assert await shopify.chunk(shopify.item(prices=NOW)) == (0, 0, 0)
        await shopify.webhook(shopify.item(prices={**NOW, "XL": 23.0}))

        assert await shopify.product_ids() == []

    async def test_takes_one_note_for_all_its_variants(self, shopify, delete):
        [product_id] = await shopify.product_ids()

        await delete(product_id)

        assert await shopify.settings() == {"unlinked_items": [[SHIRT, None, str(product_id)]]}

    async def test_without_variants_in_a_woocommerce_store(self, woo, delete):
        await delete(*await woo.product_ids())

        assert await woo.full_sync([woo.item("77", sku="MUG")]) == (0, 0, 0)

        assert await woo.product_ids() == []

    async def test_in_each_store_it_was_linked_to(self, shopify, connect, delete, db, tables):
        woo = await connect("woocommerce")
        [product_id] = await shopify.product_ids()
        db.add(tables.ProductIntegrationLink(product_id=product_id, integration_id=woo.id, external_product_id="77"))
        await db.commit()

        await delete(product_id)

        assert await woo.settings() == {"unlinked_items": [["77", None, str(product_id)]]}
        assert await shopify.settings() == {"unlinked_items": [[SHIRT, None, str(product_id)]]}

    async def test_the_same_number_in_another_store_is_another_item(
        self, shopify, connect, delete, db, tables, user_id
    ):
        """Each WooCommerce store numbers its own products. The other store's links say nothing about this one's."""
        woo = await connect("woocommerce")
        [deleted] = await shopify.product_ids()
        mug = tables.Product(user_id=user_id, name="Mug", sku="MUG", base_price=9, current_price=9)
        db.add(mug)
        await db.flush()
        db.add(tables.ProductIntegrationLink(product_id=mug.id, integration_id=woo.id, external_product_id=SHIRT))
        await db.commit()

        await delete(deleted)

        assert await shopify.settings() == {"unlinked_items": [[SHIRT, None, str(deleted)]]}
        assert "unlinked_items" not in (await woo.settings() or {})

    async def test_the_merchants_relink_imports_it_again(self, shopify, delete):
        [old] = await shopify.product_ids()
        await delete(old)

        await shopify.full_sync([shopify.item(prices=NOW)], relink=True)
        assert await shopify.full_sync([shopify.item(prices=NOW)]) == (0, 3, 0)  # a routine sync keeps it

        [new] = await shopify.product_ids()
        assert new != old
        assert len(await shopify.links()) == 3

    async def test_while_the_relink_runs_stays_deleted(self, shopify, delete):
        """The relink forgets what was deleted before it. This one is deleted after its first page."""
        other = shopify.item("77", {"one": 5.0}, sku="MUG")
        [shirt] = await shopify.product_ids()

        await shopify.full_sync([other], [shopify.item(prices=NOW)], between_pages=lambda: delete(shirt), relink=True)

        assert await shopify.links() == {("77", "one"): 5.0}
        assert shopify.skipped == {"unlinked_by_merchant": 1}

    @pytest.mark.parametrize("prices", [None, {"one": 5.0}])
    async def test_while_its_page_is_stored_stays_deleted(self, shopify, delete, modules, monkeypatch, prices):
        """The notes were read once for a page: at its first item without a link."""
        first, second = shopify.item("76", prices, sku="A"), shopify.item("77", prices, sku="B")
        await shopify.chunk(second)
        deleted = (await shopify.link_of("77")).product_id
        upsert_product = modules.handler.ProductSyncHandler.upsert_product

        async def delete_first(handler, integration, item):
            if item is second:  # over the sync's connection: SQLite lets only one of them write
                connection = await handler.db.connection()
                await delete(deleted, lambda: AsyncSession(bind=connection, join_transaction_mode="create_savepoint"))
            return await upsert_product(handler, integration, item)

        monkeypatch.setattr(modules.handler.ProductSyncHandler, "upsert_product", delete_first)
        await shopify.chunk(first, second)

        assert {item_id for item_id, _ in await shopify.links()} == {SHIRT, "76"}
        assert shopify.skipped == {"unlinked_by_merchant": 1}

    async def test_the_relink_forgets_an_item_the_store_no_longer_has(self, shopify, delete, modules):
        """It would be counted as left out for good: no sync sees it, so none can bring it back."""
        await delete(*await shopify.product_ids())
        assert modules.unlinked.items_left_out(await shopify.settings(), []) == 1

        await shopify.full_sync([shopify.item("77", {"one": 5.0}, sku="MUG")], relink=True)

        assert await shopify.settings() == {"unlinked_items": []}

    async def test_the_relink_forgets_an_unlinked_item_the_store_no_longer_has(self, woo, modules):
        """A routine sync does not: the item can come back out of the store's trash."""
        await woo.unlink(None, item_id="77")

        await woo.full_sync([woo.item("79", sku="CUP")])
        assert modules.unlinked.items_left_out(await woo.settings(), []) == 1
        await woo.full_sync([woo.item("79", sku="CUP")], relink=True)

        assert await woo.settings() == {"unlinked_items": []}

    @pytest.mark.parametrize("large", [False, True])
    async def test_the_relink_forgets_an_unlinked_size_the_item_no_longer_has(self, shopify, large):
        await shopify.unlink("M")
        noted = await shopify.settings()
        item = shopify.item(prices={size: price for size, price in NOW.items() if size != "M"})
        relink = (lambda: shopify.chunk(item, relink=True)) if large else lambda: shopify.full_sync([item], relink=True)

        item.variants_complete = False  # the store did not give all sizes
        await relink()
        assert await shopify.settings() == noted
        item.variants_complete = True
        await relink()

        assert await shopify.settings() == {"unlinked_items": []}

    async def test_the_relink_keeps_the_notes_about_products_that_exist(self, shopify):
        """They are read again when the item is unlinked once more, and say nothing while it is linked."""
        await shopify.unlink("M")
        noted = await shopify.settings()

        await shopify.full_sync([shopify.item(prices=NOW)], relink=True)

        assert await shopify.settings() == noted

    async def test_is_forgotten_when_shopify_deletes_the_item_too(self, shopify, delete):
        """Shopify deletes for good and never gives the number to another product."""
        await delete(*await shopify.product_ids())

        await shopify.deleted_in_the_store("another")
        assert len((await shopify.settings())["unlinked_items"]) == 1
        await shopify.deleted_in_the_store()

        assert await shopify.settings() == {"unlinked_items": []}

    async def test_is_not_forgotten_when_woocommerce_moves_the_item_to_its_trash(self, woo, delete):
        await delete(*await woo.product_ids())

        await woo.deleted_in_the_store("77")
        await woo.webhook(woo.item("77", sku="MUG"))  # taken out of the trash again

        assert await woo.product_ids() == []

    async def test_leaves_the_items_other_product_alone(self, shopify, delete, db, tables, user_id):
        """Another product has one of the item's variants: only the deleted product's variants are noted."""
        [deleted], link_id = await shopify.product_ids(), await shopify.link_id("M")
        medium = tables.Product(user_id=user_id, name="Medium", sku="MEDIUM", base_price=11, current_price=11)
        db.add(medium)
        await db.flush()
        (await db.get(tables.ProductIntegrationLink, link_id)).product_id = medium.id
        await db.commit()

        await delete(deleted)
        await shopify.full_sync([shopify.item(prices=NOW)])

        noted = (await shopify.settings())["unlinked_items"]
        assert sorted(noted) == [[SHIRT, "L", str(deleted)], [SHIRT, "S", str(deleted)]]
        assert await shopify.links() == {(SHIRT, "M"): 21.0}

    async def test_an_item_the_store_no_longer_has_is_not_noted(self, shopify, delete, db, tables):
        for link in (await db.execute(select(tables.ProductIntegrationLink))).scalars():
            link.sync_enabled = False
        await db.commit()

        await delete(*await shopify.product_ids())

        assert "unlinked_items" not in (await shopify.settings() or {})


class TestHowManyItemsAreLeftOut:
    @pytest.mark.parametrize(
        ("noted", "linked", "count"),
        [
            ([["1", None, "p"]], [], 1),  # a whole item
            ([["1", None, "p"]], [("1", "S")], 0),  # imported again
            ([["1", None, "p"]], [("1", None)], 0),
            ([["1", "S", "p"], ["1", "M", "p"]], [("1", "M")], 1),  # one variant of two
            ([["1", "S", "p"], ["1", "M", "p"]], [], 1),  # two variants of one product
            ([["1", "S", "p"], ["2", "M", "p"]], [], 2),
            ([["1", "S", "p"]], [("2", "S")], 1),  # another item's variant
            ([], [("1", "S")], 0),
            ("no list", [], 0),
        ],
    )
    def test_counts_store_products_with_something_left_out(self, modules, noted, linked, count):
        assert modules.unlinked.items_left_out({"unlinked_items": noted}, linked) == count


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
