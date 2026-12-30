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
from sqlalchemy.ext.asyncio import AsyncSession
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

    async def chunk(self, *items, relink=False) -> tuple:
        """What a chunk of a large Shopify store's sync does."""
        async with self._sessions() as session:
            handler = self._handler(session, adopt_by_sku=relink)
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


class TestARelinkAndASkuWrittenAnotherWay:
    """
    A push refuses a product whose SKU the store has in other letters ("shirt" and "SHIRT"): the
    merchant's relink has to link the two then.
    """

    @pytest_asyncio.fixture
    async def product(self, db, tables, user_id):
        async def product(sku, **link):
            row = tables.Product(user_id=user_id, name=sku, sku=sku, base_price=9, current_price=9)
            db.add(row)
            await db.flush()
            if link:
                db.add(tables.ProductIntegrationLink(product_id=row.id, external_product_id="1", **link))
            await db.commit()
            return row.id

        return product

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

    async def test_a_routine_sync_still_makes_a_product_of_its_own(self, connect, product):
        shop = await connect("woocommerce")
        mug = await product("mug-1")

        await shop.full_sync([shop.item("77", sku="MUG-1")])

        assert (await shop.link_of("77")).product_id != mug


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


class TestADeletedProduct:
    """BUG-657: the next sync imported a product the merchant had deleted here again, as a new one."""

    @pytest_asyncio.fixture
    async def delete(self, sqlite, session_factory, user_id):
        service = importlib.import_module("services.products.product_service").ProductService
        related = importlib.import_module("services.products.cascade_delete").PRODUCT_DEPENDENCIES
        async with sqlite.engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all, tables=[model.__table__ for model, _, _ in related])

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
