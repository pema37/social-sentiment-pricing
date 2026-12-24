"""
All variants of a Shopify product are read, however many it has (BUG-656, 2026-12-24).

A product can have 2,048 variants, and a list of products gives 250 of each. The variants after those got no
link, so no price change reached them. As nobody could tell whether an answer with 250 variants was the whole
product, a sync never unlinked a variant of such a product.

Shopify gives all of them when it is asked for one product. fetch_single_product asks that way, and
fetch_products does for a product with more variants than came with the list. When that query fails, the
fetch fails as it does when the list fails: part of the variants, taken for all of them, would leave variants
without a link, or turn off the links of variants the store still has.

The real service, its real client and (for the syncs) the real handler on SQLite; the store is the
network's stand-in (conftest.py).
"""

import importlib
import json
import re
from types import SimpleNamespace

import httpx
import pytest
from sqlmodel import select

pytestmark = pytest.mark.timeout(300)

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN = "shpat_the_merchants_access_token"
REMOTE_TEXT = "remote-text-9f2c"

MALFORMED_VARIANTS = "Shopify's answer has a list of a product's variants this app cannot read"


def variant_ids(product: int, first: int, last: int) -> list[str]:
    return [str(product * 10_000 + number) for number in range(first, last + 1)]


def variants(ids: list[str], *, more: bool = False) -> dict:
    return {
        "edges": [
            {
                "node": {
                    "id": f"gid://shopify/ProductVariant/{variant}",
                    "title": f"No. {variant}",
                    "price": "10.00",
                    "sku": f"SKU-{variant}",
                    "compareAtPrice": None,
                    "inventoryQuantity": 1,
                }
            }
            for variant in ids
        ],
        "pageInfo": {"hasNextPage": more},
    }


class Store:
    """
    Answers the product queries for its products, {product id: its variants' ids}, within Shopify's limits:
    250 variants with each product of a list, 2,048 with a product asked for on its own.
    """

    def __init__(self, products: dict[int, list[str]]):
        self.products = products
        self.lists = 0  # the queries for a list of products
        self.asked_for: list[str] = []  # the products asked for on their own
        self.failure = None  # what every query for one product gets instead: an answer, or an exception
        self.lists_fail_too = False
        self.after_a_list = None  # a function called once a list was answered

    def _product(self, product: int, query: str, most: int) -> dict:
        first = int(re.search(r"variants\(first: (\d+)\)", query).group(1))
        assert first <= most, f"Shopify: first cannot exceed {most}"
        ids = self.products[product]
        return {
            "id": f"gid://shopify/Product/{product}",
            "title": f"Product {product}",
            "media": {"edges": []},
            "variants": variants(ids[:first], more=len(ids) > first),
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        query, variables = body["query"], body.get("variables") or {}
        is_list = "products(" in query
        if is_list:
            self.lists += 1
        else:
            self.asked_for.append(variables["id"].rsplit("/", 1)[-1])
        if self.failure is not None and (self.lists_fail_too or not is_list):
            if isinstance(self.failure, Exception):
                raise self.failure
            return self.failure
        if is_list:
            edges = [{"node": self._product(product, query, 250), "cursor": f"p{product}"} for product in self.products]
            data = {"products": {"edges": edges, "pageInfo": {"hasNextPage": False}}}
            if self.after_a_list:
                self.after_a_list()
        else:
            product = int(self.asked_for[-1])
            data = {"product": self._product(product, query, 2_048) if product in self.products else None}
        return httpx.Response(200, json={"data": data})


@pytest.fixture
def modules(real_application_modules):
    return SimpleNamespace(
        client=importlib.import_module("services.integration.shopify_products"),
        errors=importlib.import_module("services.integration.exceptions"),
        handler=importlib.import_module("services.integration.handlers.product_sync_handler").ProductSyncHandler,
        products=importlib.import_module("services.integration.repositories.product_repo").ProductRepository,
        links=importlib.import_module("services.integration.repositories.link_repo").LinkRepository,
        encrypt=importlib.import_module("core.encryption").encrypt_token,
    )


@pytest.fixture
def svc(network):
    return importlib.import_module("services.integration.shopify_service").ShopifyService()


@pytest.fixture
def store(network):
    """Product 7 with 600 variants, between two with one each."""
    store = Store({6: variant_ids(6, 1, 1), 7: variant_ids(7, 1, 600), 8: variant_ids(8, 1, 1)})
    network.answer("POST", GRAPHQL_URL, store)
    return store


def ids_of(product) -> list[str]:
    return [variant.id for variant in product.variants]


# ---------------------------------------------------------------------------
# Every variant, in the store's order
# ---------------------------------------------------------------------------


class TestAProductWith600Variants:
    async def test_in_a_list_with_others(self, svc, store):
        result = await svc.fetch_products(SHOP, TOKEN)

        assert result.success is True
        assert {product.id: ids_of(product) for product in result.products} == {
            str(product): ids for product, ids in store.products.items()
        }
        assert [product.id for product in result.products] == ["6", "7", "8"]
        assert all(product.variants_complete for product in result.products)
        assert (store.lists, store.asked_for) == (1, ["7"])  # the other two came whole with the list

    async def test_on_its_own(self, svc, store):
        product = await svc.fetch_single_product(SHOP, TOKEN, "7")

        assert (ids_of(product), product.variants_complete) == (store.products[7], True)
        assert (store.lists, store.asked_for) == (0, ["7"])

    async def test_a_variant_after_the_first_250_is_read_like_one_of_them(self, svc, store):
        _, product, _ = (await svc.fetch_products(SHOP, TOKEN)).products

        for variant in (product.variants[0], product.variants[-1]):
            assert (variant.title, variant.price, variant.sku, variant.inventory_quantity) == (
                f"No. {variant.id}",
                10.0,
                f"SKU-{variant.id}",
                1,
            )


class TestHowManyQueriesAProductTakes:
    @pytest.mark.parametrize(("number", "of_its_own"), [(1, 0), (249, 0), (250, 0), (251, 1), (2_048, 1)])
    async def test_one_more_when_it_has_more_than_the_list_gives(self, svc, store, number, of_its_own):
        """2,048: the most variants Shopify allows a product."""
        store.products = {7: variant_ids(7, 1, number)}

        (product,) = (await svc.fetch_products(SHOP, TOKEN)).products

        assert (ids_of(product), product.variants_complete) == (store.products[7], True)
        assert (store.lists, len(store.asked_for)) == (1, of_its_own)


class TestAProductWithMoreVariantsThanShopifyGives:
    async def test_is_known_not_to_be_whole(self, svc, store):
        """Shopify can raise a store's limit. Its first 2,048 are used, and no link is turned off for them."""
        store.products = {7: variant_ids(7, 1, 2_049)}

        (listed,) = (await svc.fetch_products(SHOP, TOKEN)).products
        single = await svc.fetch_single_product(SHOP, TOKEN, "7")

        assert ids_of(listed) == ids_of(single) == store.products[7][:2_048]
        assert (listed.variants_complete, single.variants_complete) == (False, False)
        assert store.asked_for == ["7", "7"]


# ---------------------------------------------------------------------------
# A product that cannot be had on its own: no list, never part of a product
# ---------------------------------------------------------------------------


def graphql_error(code: str) -> httpx.Response:
    return httpx.Response(200, json={"errors": [{"message": REMOTE_TEXT, "extensions": {"code": code}}]})


class TestAProductThatFailsOnItsOwn:
    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(httpx.Response(401), id="401"),
            pytest.param(httpx.Response(429), id="429"),
            pytest.param(httpx.Response(503, text=REMOTE_TEXT), id="503"),
            pytest.param(httpx.ConnectError(REMOTE_TEXT), id="no-connection"),
            pytest.param(graphql_error("THROTTLED"), id="throttled"),
            pytest.param(graphql_error("ACCESS_DENIED"), id="graphql-error"),
            pytest.param(httpx.Response(200, text=REMOTE_TEXT), id="not-json"),
            pytest.param(httpx.Response(200, json={"data": None}), id="no-data"),
        ],
    )
    async def test_fails_the_list_as_the_lists_own_failure_does(self, svc, store, failure):
        store.failure, store.lists_fail_too = failure, True
        the_list_failed = await svc.fetch_products(SHOP, TOKEN)
        assert store.asked_for == []
        store.lists_fail_too = False

        result = await svc.fetch_products(SHOP, TOKEN)

        assert store.asked_for
        assert (result.success, result.products) == (False, None)
        assert result.error == the_list_failed.error
        assert REMOTE_TEXT not in result.error


A_VARIANT = {"node": {"id": "gid://shopify/ProductVariant/1", "price": "10.00"}}
NO_MORE = {"hasNextPage": False}


class TestAProductOnItsOwnThatCannotBeRead:
    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param({"product": None}, id="the-product-is-gone"),
            pytest.param({}, id="no-product"),
            pytest.param({"product": {"variants": None}}, id="variants-null"),
            pytest.param({"product": {"variants": {"pageInfo": NO_MORE}}}, id="no-edges"),
            pytest.param({"product": {"variants": {"edges": [], "pageInfo": NO_MORE}}}, id="no-variant"),
            pytest.param({"product": {"variants": {"edges": [A_VARIANT]}}}, id="no-page-info"),
            pytest.param(
                {"product": {"variants": {"edges": [A_VARIANT], "pageInfo": {"hasNextPage": None}}}},
                id="has-next-page-null",
            ),
        ],
    )
    async def test_fails_the_list_with_a_fixed_text(self, svc, store, answer):
        store.failure = httpx.Response(200, json={"data": answer})

        result = await svc.fetch_products(SHOP, TOKEN)

        assert (result.success, result.products, result.error) == (False, None, MALFORMED_VARIANTS)
        assert store.asked_for == ["7"]


class TestAnAnswerThatDoesNotSayWhetherThereAreMore:
    @pytest.mark.parametrize("page_info", [None, {}, {"hasNextPage": None}])
    async def test_is_not_taken_for_all_of_them(self, svc, store, monkeypatch, page_info):
        """Shopify always says it. Such an answer is used as before, and no variant is unlinked by it."""
        answered = {"id": "gid://shopify/Product/7", "variants": {**variants(["70001"]), "pageInfo": page_info}}
        monkeypatch.setattr(store, "_product", lambda *_: answered)
        store.products = {7: ["70001"]}

        (listed,) = (await svc.fetch_products(SHOP, TOKEN)).products
        assert store.asked_for == []
        single = await svc.fetch_single_product(SHOP, TOKEN, "7")

        for product in (listed, single):
            assert (ids_of(product), product.variants_complete) == (["70001"], False)


# ---------------------------------------------------------------------------
# What a full sync makes of it
# ---------------------------------------------------------------------------


@pytest.fixture
async def linked_shop(session_factory, tables, modules, monkeypatch, svc):
    """
    The shop here, with one product: linked to variants 1 and 300 of product 7, and to one the store has
    no longer. `sync()` is a full sync; `links()` the variants of the links that are on (or off).
    """
    async with session_factory() as session:
        merchant = tables.User(email="merchant@example.test", hashed_password="x", is_active=True)
        session.add(merchant)
        await session.flush()
        integration = tables.Integration(
            user_id=merchant.id,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url=SHOP,
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=modules.encrypt(TOKEN),
        )
        product = tables.Product(user_id=merchant.id, name="Product 7", sku="MINE", base_price=10, current_price=10)
        session.add_all([integration, product])
        await session.flush()
        session.add_all(
            tables.ProductIntegrationLink(
                product_id=product.id,
                integration_id=integration.id,
                external_product_id="7",
                external_variant_id=variant,
            )
            for variant in ("70001", "70300", "gone")
        )
        await session.commit()
    monkeypatch.setitem(modules.handler._services, tables.EcommercePlatform.SHOPIFY, svc)

    async def sync():
        async with session_factory() as session:
            handler = modules.handler(session, modules.products(session), modules.links(session))
            stored = await session.get(tables.Integration, integration.id)
            return await handler.sync_all_products(stored, "full")

    async def links(on=True):
        async with session_factory() as session:
            rows = (await session.execute(select(tables.ProductIntegrationLink))).scalars().all()
        return sorted(row.external_variant_id for row in rows if row.sync_enabled is on)

    return SimpleNamespace(sync=sync, links=links)


class TestAFullSync:
    async def test_links_every_variant_and_unlinks_one_that_is_gone(self, store, linked_shop):
        store.products = {7: variant_ids(7, 1, 300)}

        _created, _updated, deleted = await linked_shop.sync()

        assert deleted == 1
        assert await linked_shop.links() == store.products[7]
        assert await linked_shop.links(on=False) == ["gone"]

    async def test_keeps_the_links_of_variants_that_change_places_meanwhile(self, store, linked_shop):
        """Read page by page, those that move past the edge of a page would be missed, and unlinked."""
        store.products = {7: [*variant_ids(7, 1, 600), "gone"]}
        await linked_shop.sync()

        def the_merchant_sorts_them():
            ids = store.products[7]
            store.products[7] = ids[-100:] + ids[50:-100]  # and 50 of the first page are deleted

        store.after_a_list = the_merchant_sorts_them

        _created, _updated, deleted = await linked_shop.sync()

        assert deleted == 50
        assert set(await linked_shop.links()) == set(store.products[7])

    async def test_that_cannot_read_them_all_changes_no_link(self, store, linked_shop):
        store.products = {7: variant_ids(7, 1, 300)}
        store.failure = httpx.Response(503)

        with pytest.raises(Exception, match="Could not fetch products from your store"):
            await linked_shop.sync()

        assert (await linked_shop.links(), await linked_shop.links(on=False)) == (["70001", "70300", "gone"], [])
