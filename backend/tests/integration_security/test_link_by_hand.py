"""
A product is linked by hand only to an item its store has (2026-12-30).

POST /products/{id}/link took any external_product_id: every later price then went to an item that is
not there, or to one the merchant had not meant. It asks the store now, with the merchant's own
connection, before a link is made or changed: 404 for an id it does not know, 503 when it gives no
answer, 400 when it is not connected or another product has the item. The link takes the price the
store has just given; it was the product's own price here.

main.py's application on real rows and with the real store clients (conftest.py). That no connection
is held while the store answers is in test_store_routes_hold_no_connection.py.
"""

import importlib
import json
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

# The first test pays for importing the whole application.
pytestmark = pytest.mark.timeout(300)

STORE = "https://store.example"
SHOP = "a-shop.myshopify.com"
GRAPHQL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
RECONNECT_CODE = "CREDENTIALS_INVALID_RECONNECT_REQUIRED"

NO_PRODUCT = "The store has no product with this ID"
NO_VARIANT = "This product of the store has no variant with this ID"
NOT_ASKED = "The store could not be asked for this product just now. Nothing was linked: try again in a few minutes."
NOT_CONNECTED = "Integration is not active. Reconnect the store, then try again."
ALREADY_LINKED = "This external product variant is already linked"
UNREADABLE = "The store's saved credentials could not be read. Reconnect the store."

WOO_PRODUCT = {
    "id": 77,
    "name": "Serum",
    "type": "simple",
    "status": "publish",
    "price": "35.00",
    "regular_price": "45.00",
    "sale_price": "35.00",
}
WOO_VARIATION = {"id": 79, "parent_id": 77, "price": "36.50", "regular_price": "36.50"}
UNKNOWN_ID = {"code": "woocommerce_rest_product_invalid_id", "message": "Invalid ID.", "data": {"status": 404}}
UNKNOWN_VARIATION = {**UNKNOWN_ID, "code": "woocommerce_rest_product_variation_invalid_id"}


def shopify_product(*prices, more=False):
    """Shopify's answer for product 77, with a variant (701, 702, ...) per price."""
    variants = [
        {"node": {"id": f"gid://shopify/ProductVariant/{701 + n}", "title": f"Size {n}", "price": price}}
        for n, price in enumerate(prices)
    ]
    connection = {"edges": variants, "pageInfo": {"hasNextPage": more}}
    return {"id": "gid://shopify/Product/77", "title": "Serum", "variants": connection}


def shopify_with(product, **answer):
    """What answers the shop's GraphQL requests: `product` for the id 77, null for any other."""

    def respond(request):
        asked_for = json.loads(request.content)["variables"]["id"]
        found = product if asked_for == "gid://shopify/Product/77" else None
        return httpx.Response(200, json={"data": {"product": found}, **answer})

    return respond


@pytest_asyncio.fixture
async def shop(engine, tables, account, api, network):
    """
    A merchant's product (40.00), a WooCommerce store with the product 77, and a Shopify shop with a
    product 77 in two sizes. link(store, item, variant) sends the request.
    """
    own = await account()
    encrypt = importlib.import_module("core.encryption").encrypt_token
    sessions = importlib.import_module("db.session").async_session
    platforms = tables.EcommercePlatform
    product = tables.Product(user_id=own.id, name="Serum", sku="S-1", current_price=Decimal(40))
    woo = tables.Integration(
        user_id=own.id,
        platform=platforms.WOOCOMMERCE,
        store_url=STORE,
        access_token_encrypted=encrypt("ck_0123456789:cs_0123456789"),
    )
    shopify = tables.Integration(
        user_id=own.id, platform=platforms.SHOPIFY, store_url=SHOP, access_token_encrypted=encrypt("shpat_a-token")
    )
    async with sessions() as db:
        db.add_all([product, woo, shopify])
        await db.commit()

    network.resolve("store.example")
    network.answer("GET", f"{STORE}/wp-json/wc/v3/products/77", httpx.Response(200, json=WOO_PRODUCT))
    network.answer("GET", f"{STORE}/wp-json/wc/v3/products/78", httpx.Response(404, json=UNKNOWN_ID))
    network.answer("POST", GRAPHQL, shopify_with(shopify_product("35.00", "38.00")))
    stores = {"woocommerce": woo, "shopify": shopify}

    async def link(store, item, variant=None):
        ids = {"external_product_id": item, "external_variant_id": variant}
        path = f"/api/v1/products/{product.id}/link"
        return await api.post(path, headers=own.headers, json={"integration_id": str(stores[store].id), **ids})

    async def links():
        async with sessions() as db:
            rows = (await db.execute(select(tables.ProductIntegrationLink))).scalars().all()
        return [(row.external_product_id, row.external_variant_id, row.external_price) for row in rows]

    async def change(row, **fields):
        async with sessions() as db:
            stored = await db.get(type(row), row.id)
            for name, value in fields.items():
                setattr(stored, name, value)
            await db.commit()

    async def add(row):
        async with sessions() as db:
            db.add(row)
            await db.commit()

    async def stored(row):
        async with sessions() as db:
            return await db.get(type(row), row.id)

    return SimpleNamespace(
        own=own, product=product, stores=stores, link=link, links=links, change=change, add=add, stored=stored
    )


each_store = pytest.mark.parametrize("store", ["woocommerce", "shopify"])


class TestAnItemTheStoreHas:
    @each_store
    async def test_is_linked_with_the_price_the_store_gives(self, shop, network, tables, store):
        response = await shop.link(store, "77")

        assert response.status_code == 200, response.text
        assert await shop.links() == [("77", None, 35.0)]
        [request] = network.requests
        signed_in_with = {"woocommerce": "authorization", "shopify": "x-shopify-access-token"}[store]
        assert request.headers[signed_in_with]

    async def test_so_is_a_variant_of_it(self, shop):
        assert (await shop.link("shopify", "77", "702")).status_code == 200
        assert await shop.links() == [("77", "702", 38.0)]

    async def test_and_a_variation_at_its_own_address(self, shop, network):
        """A WooCommerce product names its variations by id only."""
        variation = f"{STORE}/wp-json/wc/v3/products/77/variations/79"
        network.answer("GET", variation, httpx.Response(200, json=WOO_VARIATION))

        assert (await shop.link("woocommerce", "77", "79")).status_code == 200
        assert await shop.links() == [("77", "79", 36.5)]

    async def test_the_products_own_id_is_no_variant(self, shop, network):
        """How links without a variant were written once (migration cbc9741ade41)."""
        assert (await shop.link("woocommerce", "77", "77")).status_code == 200
        assert len(network.sent) == 1

    async def test_a_link_the_product_has_is_pointed_at_it(self, shop, tables):
        """The price was the one of the item before: a push to several stores compares the stores' prices."""
        store = shop.stores["woocommerce"]
        await shop.add(
            tables.ProductIntegrationLink(
                product_id=shop.product.id, integration_id=store.id, external_product_id="76", external_price=12.0
            )
        )

        response = await shop.link("woocommerce", "77")

        assert response.json()["message"] == "Updated existing link"
        assert await shop.links() == [("77", None, 35.0)]


class TestAnItemTheStoreDoesNotKnow:
    @each_store
    async def test_is_refused(self, shop, store):
        response = await shop.link(store, "78")

        assert (response.status_code, response.json()["detail"]) == (404, NO_PRODUCT)
        assert await shop.links() == []

    @each_store
    @pytest.mark.parametrize(
        "item",
        [
            "",
            "serum",
            " 77",
            "077",  # WooCommerce reads it as 77, and no sync would find the link
            "\u0667\u0667",  # 77 in Arabic digits
            "gid://shopify/Product/77",
            "77/../../orders",
            "9" * 40,
        ],
    )
    async def test_what_is_no_id_is_not_asked_for(self, shop, network, store, item):
        response = await shop.link(store, item)

        assert (response.status_code, response.json()["detail"]) == (404, NO_PRODUCT)
        assert network.sent == []
        assert await shop.links() == []

    async def test_a_variant_it_does_not_have(self, shop):
        response = await shop.link("shopify", "77", "999")

        assert (response.status_code, response.json()["detail"]) == (404, NO_VARIANT)
        assert await shop.links() == []

    @pytest.mark.parametrize("variation", ["999", "../../orders"])
    async def test_a_variation_it_does_not_have(self, shop, network, variation):
        address = f"{STORE}/wp-json/wc/v3/products/77/variations/999"
        network.answer("GET", address, httpx.Response(404, json=UNKNOWN_VARIATION))

        response = await shop.link("woocommerce", "77", variation)

        assert (response.status_code, response.json()["detail"]) == (404, NO_VARIANT)
        assert await shop.links() == []

    async def test_the_link_there_is_stays(self, shop, tables):
        store = shop.stores["woocommerce"]
        link = tables.ProductIntegrationLink(
            product_id=shop.product.id, integration_id=store.id, external_product_id="77", external_price=12.0
        )
        await shop.add(link)

        assert (await shop.link("woocommerce", "78")).status_code == 404
        assert await shop.links() == [("77", None, 12.0)]


class TestAStoreThatGivesNoAnswer:
    @pytest.mark.parametrize(
        "answer",
        [
            httpx.ConnectTimeout("no answer"),
            httpx.Response(502, text="Bad gateway"),
            httpx.Response(401, json={"code": "woocommerce_rest_cannot_view"}),
            httpx.Response(404, text="<html>Not found</html>"),  # not WooCommerce's answer
            httpx.Response(200, text="<html>Maintenance</html>"),
        ],
        ids=["timeout", "502", "401", "404 of a page", "200 of a page"],
    )
    async def test_makes_no_link(self, shop, network, answer):
        network.answer("GET", f"{STORE}/wp-json/wc/v3/products/77", answer)

        response = await shop.link("woocommerce", "77")

        assert (response.status_code, response.json()["detail"]) == (503, NOT_ASKED)
        assert await shop.links() == []

    async def test_nor_does_a_shop_that_answers_with_an_error(self, shop, network):
        """A null product next to an error is no answer."""
        errors = [{"message": "Access denied", "extensions": {"code": "ACCESS_DENIED"}}]
        network.answer("POST", GRAPHQL, shopify_with(None, errors=errors))

        response = await shop.link("shopify", "77")

        assert (response.status_code, response.json()["detail"]) == (503, NOT_ASKED)
        assert await shop.links() == []

    async def test_nor_a_variation_nobody_answers_for(self, shop, network):
        address = f"{STORE}/wp-json/wc/v3/products/77/variations/79"
        network.answer("GET", address, httpx.ConnectTimeout("no answer"))

        response = await shop.link("woocommerce", "77", "79")

        assert (response.status_code, response.json()["detail"]) == (503, NOT_ASKED)
        assert await shop.links() == []

    async def test_nor_a_list_of_variants_that_is_cut_off(self, shop, network):
        network.answer("POST", GRAPHQL, shopify_with(shopify_product("35.00", more=True)))

        response = await shop.link("shopify", "77", "999")

        assert (response.status_code, response.json()["detail"]) == (503, NOT_ASKED)
        assert await shop.links() == []

    async def test_leaves_the_link_there_is(self, shop, network, tables):
        store = shop.stores["woocommerce"]
        link = tables.ProductIntegrationLink(
            product_id=shop.product.id, integration_id=store.id, external_product_id="76", external_price=12.0
        )
        await shop.add(link)
        network.answer("GET", f"{STORE}/wp-json/wc/v3/products/77", httpx.ConnectTimeout("no answer"))

        assert (await shop.link("woocommerce", "77")).status_code == 503
        assert await shop.links() == [("76", None, 12.0)]


class TestAStoreThatCannotBeAsked:
    @each_store
    @pytest.mark.parametrize("status", ["PAUSED", "DISCONNECTED"])
    async def test_a_store_that_is_not_connected(self, shop, network, tables, store, status):
        await shop.change(shop.stores[store], status=tables.IntegrationStatus[status])

        response = await shop.link(store, "77")

        assert (response.status_code, response.json()["detail"]) == (400, NOT_CONNECTED)
        assert network.sent == []
        assert await shop.links() == []

    @each_store
    async def test_credentials_that_cannot_be_read(self, shop, network, store):
        """No later try would get an answer: the store is one to reconnect, as after a push."""
        await shop.change(shop.stores[store], access_token_encrypted=b"written-under-another-key")

        response = await shop.link(store, "77")

        assert (response.status_code, response.json()["detail"]) == (400, UNREADABLE)
        assert network.sent == []
        assert await shop.links() == []
        kept = await shop.stored(shop.stores[store])
        assert (kept.status.value, kept.error_message) == ("error", RECONNECT_CODE)

    async def test_a_store_in_error_is_asked(self, shop, tables):
        await shop.change(shop.stores["woocommerce"], status=tables.IntegrationStatus.ERROR)

        assert (await shop.link("woocommerce", "77")).status_code == 200


class TestWhatChangesWhileTheStoreAnswers:
    """The store has the product, and says so after the change."""

    @pytest.fixture
    def meanwhile(self, network, monkeypatch):
        answer = network._answer

        def happens(change):
            async def after_the_change(request):
                await change()
                return await answer(request)

            monkeypatch.setattr(network, "_answer", after_the_change)

        return happens

    async def test_the_store_is_disconnected(self, shop, meanwhile, tables):
        gone = tables.IntegrationStatus.DISCONNECTED
        meanwhile(lambda: shop.change(shop.stores["woocommerce"], status=gone))

        response = await shop.link("woocommerce", "77")

        assert (response.status_code, response.json()["detail"]) == (400, NOT_CONNECTED)
        assert await shop.links() == []

    async def test_the_product_is_deleted(self, shop, meanwhile, tables):
        async def delete():
            async with importlib.import_module("db.session").async_session() as db:
                await db.delete(await db.get(tables.Product, shop.product.id))
                await db.commit()

        meanwhile(delete)

        response = await shop.link("woocommerce", "77")

        assert (response.status_code, response.json()["detail"]) == (404, "Product not found")
        assert await shop.links() == []

    async def test_the_item_is_linked(self, shop, meanwhile, tables):
        """By a sync, to a product it has just made."""
        store = shop.stores["woocommerce"]
        other = tables.Product(user_id=shop.own.id, name="Another serum", sku="S-2", current_price=Decimal(35))

        async def a_sync_links_it():
            await shop.add(other)
            await shop.add(
                tables.ProductIntegrationLink(product_id=other.id, integration_id=store.id, external_product_id="77")
            )

        meanwhile(a_sync_links_it)

        response = await shop.link("woocommerce", "77")

        assert (response.status_code, response.json()["detail"]) == (400, ALREADY_LINKED)
        assert len(await shop.links()) == 1


class TestAnItemOfAnotherProduct:
    """Both products would set its price."""

    @pytest_asyncio.fixture
    async def linked(self, shop, tables):
        """link(variant) of a second product to the item 77."""
        other = tables.Product(user_id=shop.own.id, name="Another serum", sku="S-2", current_price=Decimal(35))
        await shop.add(other)

        async def link(store, variant):
            await shop.add(
                tables.ProductIntegrationLink(
                    product_id=other.id,
                    integration_id=shop.stores[store].id,
                    external_product_id="77",
                    external_variant_id=variant,
                )
            )

        return link

    @pytest.mark.parametrize("stored", [None, "77"])
    @pytest.mark.parametrize("named", [None, "77"])
    async def test_is_refused(self, shop, linked, stored, named):
        """A link without a variant has two forms (unlinked_items.store_item)."""
        await linked("woocommerce", stored)

        response = await shop.link("woocommerce", "77", named)

        assert (response.status_code, response.json()["detail"]) == (400, ALREADY_LINKED)
        assert await shop.links() == [("77", stored, None)]

    async def test_so_is_a_variant(self, shop, linked):
        await linked("shopify", "702")

        response = await shop.link("shopify", "77", "702")

        assert (response.status_code, response.json()["detail"]) == (400, ALREADY_LINKED)
        assert len(await shop.links()) == 1

    async def test_its_other_variants_are_free(self, shop, linked):
        await linked("shopify", "702")

        assert (await shop.link("shopify", "77", "701")).status_code == 200
        assert len(await shop.links()) == 2


async def test_another_merchants_store_is_not_asked(shop, network, account):
    shop.own.headers = (await account()).headers

    response = await shop.link("woocommerce", "77")

    assert response.status_code == 404
    assert network.sent == []
