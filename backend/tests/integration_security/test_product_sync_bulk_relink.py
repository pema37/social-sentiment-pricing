"""
Pushing a product whose link to a store is disabled (BUG-461), and which stores the bulk
push goes to. Also, for api/v1/routes/product_sync.py: its session dependency (BUG-060)
and GET /products/{id}/sync-status, for a linked product and for links the store no
longer has (BUG-473, TestSyncStatus), and the unlink of the one link the card's row names
(TestUnlinkOneLink).

A full product sync disables the link of every product it did not see in the store
(LinkRepository.disable_missing), and a products/delete webhook does the same. Such a
product is no longer linked: no price change goes through a disabled link. The bulk push
(POST /products/sync/bulk) treated it as linked all the same: "products without links"
was every product without any link, in any state and to any store. So it was never pushed
or relinked, and POST /products/{id}/sync answered "Product already linked" for it.

Creating it again is only right when the store no longer has it: a sync whose fetch
simply missed a product disables its link too, and a second productCreate then puts a
second copy in the merchant's store. So the store is asked first:
  * it still has the product: the link is re-enabled, nothing is created;
  * it answers that there is no such product: the product is pushed as a new store
    product and the stale link is replaced by the link to it;
  * anything else (an error, a refused token, throttling, an answer that says neither):
    nothing is created, nothing changes, and the result says why.

The store may also have the item without any link to it (it was unlinked, or the product was
imported from a file): Shopify is asked for the SKU before a product is created, since it
takes a second one with the same SKU (BUG-667, TestAnItemTheStoreHasAlready).

The bulk route also honours integration_id now: only that store, and only when it is the
caller's and active.

Two pushes of one product to one store at once (two tabs, a bulk run and a single sync)
used to decide side by side: both read the disabled link, both heard "gone" from the
store, both created a store product, and one of the two was left in the merchant's store
with no link (the same with no link at all). Now they run one after the other, the second
deciding from the link the first one left (TestTwoPushesAtOnce).

Everything real but the network (conftest.py): the route module loaded from its file,
ProductSyncService, the Shopify and WooCommerce services, an AsyncSession on SQLite, and
the two stores behind httpx.MockTransport, which records every request. SQLite has no
advisory locks: TestTwoPushesAtOnce gives its sessions Postgres' (AdvisoryLocks).
"""

import asyncio
import importlib
import importlib.util
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import TextClause, event
from sqlmodel import select

ROUTE_FILE = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "product_sync.py"
BACKEND_URL = "https://api.actualprice.test"

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
SHOPIFY_TOKEN = "shpat_the_merchants_access_token"

WOO_STORE = "https://shop.example"
WOO_PRODUCTS = f"{WOO_STORE}/wp-json/wc/v3/products"
WOO_KEYS = "ck_0123456789abcdef0123456789abcdef01234567:cs_fedcba9876543210fedcba9876543210fedcba98"

# last_price_pull_at of every link a test stores: a relink must move it.
LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)

# The class itself, kept before the `network` fixture replaces httpx.AsyncClient.
_REAL_ASYNC_CLIENT = httpx.AsyncClient


# ---------------------------------------------------------------------------
# The stores
# ---------------------------------------------------------------------------


def shopify_product_node(product_id: str, variant_ids: list[str], prices: dict | None = None) -> dict:
    """
    A product as the ProductFields fragment returns it (ShopifyProductsMixin). `prices`:
    variant id -> (price, compareAtPrice) as Shopify writes them; ("19.99", None) otherwise.
    """
    prices = prices or {}
    return {
        "id": f"gid://shopify/Product/{product_id}",
        "title": "Widget",
        "descriptionHtml": "",
        "vendor": "",
        "productType": "",
        "tags": [],
        "status": "ACTIVE",
        "createdAt": "2026-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
        "media": {"edges": []},
        "variants": {
            "edges": [
                {
                    "node": {
                        "id": f"gid://shopify/ProductVariant/{variant_id}",
                        "title": "Default Title",
                        "price": prices.get(variant_id, ("19.99", None))[0],
                        "sku": "W-1",
                        "compareAtPrice": prices.get(variant_id, ("19.99", None))[1],
                        "inventoryQuantity": 5,
                    }
                }
                for variant_id in variant_ids
            ]
        },
    }


class ShopifyStore:
    """
    The shop's GraphQL endpoint. `products`: numeric product id -> its variant ids;
    `prices`: variant id -> (price, compareAtPrice), for variants not priced ("19.99", None);
    `skus`: variant id -> its SKU, "W-1" for the others. The search for a SKU before a product
    is created is answered from them and not listed in `calls`.

    `calls` lists what was asked, in order: ("fetch", id) for the product query with the
    ProductFields fragment (ShopifyService.fetch_single_product), ("check", id) for any
    other product query, ("create", None) for productCreate, ("update", product id) for
    productVariantsBulkUpdate (which prices the variants it names, `variant_updates` keeps
    what it was sent) and ("delete", product id) for productDelete (`deleted` lists them).
    `fail[kind]`, when set, answers that kind of request instead (an httpx.Response or an
    exception to raise); every query about a product id in `broken` gets a 500.
    """

    def __init__(self, network):
        self.products: dict[str, list[str]] = {}
        self.prices: dict[str, tuple[str, str | None]] = {}
        self.skus: dict[str, str] = {}
        self.calls: list[tuple[str, str | None]] = []
        self.created: list[tuple[str, str]] = []
        self.variant_updates: list[dict] = []
        self.deleted: list[str] = []
        self.fail: dict[str, object] = {}
        self.broken: set[str] = set()
        self._next_id = 900
        network.answer("POST", GRAPHQL_URL, self._handle)

    @property
    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.calls]

    def _handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Shopify-Access-Token"] == SHOPIFY_TOKEN
        body = json.loads(request.content)
        query, variables = body["query"], body.get("variables") or {}
        if "productVariants(" in query:
            return self._search(variables["query"])
        if "productCreate(" in query:
            kind, product_id = "create", None
        elif "productVariantsBulkUpdate(" in query:
            kind, product_id = "update", variables["productId"].rsplit("/", 1)[-1]
        elif "productDelete(" in query:
            kind, product_id = "delete", variables["input"]["id"].rsplit("/", 1)[-1]
        else:
            product_id = variables["id"].rsplit("/", 1)[-1]
            kind = "fetch" if "ProductFields" in query else "check"
        self.calls.append((kind, product_id))
        failure = self.fail.get(kind)
        if isinstance(failure, BaseException):
            raise failure
        if failure is not None:
            return failure
        if kind == "create":
            return self._create()
        if kind == "update":
            return self._update(variables["variants"])
        if kind == "delete":
            return self._delete(product_id)
        if product_id in self.broken:
            return httpx.Response(500, text="Internal Server Error")
        variants = self.products.get(product_id)
        node = shopify_product_node(product_id, variants, self.prices) if variants is not None else None
        return httpx.Response(200, json={"data": {"product": node}})

    def _search(self, query: str) -> httpx.Response:
        sku = query.removeprefix('sku:"').removesuffix('"')
        nodes = [
            {
                "id": f"gid://shopify/ProductVariant/{variant_id}",
                "sku": self.skus.get(variant_id, "W-1"),
                "product": {"id": f"gid://shopify/Product/{product_id}", "title": "The store's widget"},
            }
            for product_id, variant_ids in self.products.items()
            for variant_id in variant_ids
            if sku in self.skus.get(variant_id, "W-1")
        ]
        found = {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}
        return httpx.Response(200, json={"data": {"productVariants": found}})

    def _create(self) -> httpx.Response:
        """A product with its one default variant, priced as Shopify prices it: 0.00."""
        product_id, variant_id = str(self._next_id), str(self._next_id + 1)
        self._next_id += 2
        self.products[product_id] = [variant_id]
        self.prices[variant_id] = ("0.00", None)
        self.created.append((product_id, variant_id))
        product = {
            "id": f"gid://shopify/Product/{product_id}",
            "variants": {"edges": [{"node": {"id": f"gid://shopify/ProductVariant/{variant_id}"}}]},
        }
        return httpx.Response(200, json={"data": {"productCreate": {"product": product, "userErrors": []}}})

    def _update(self, variants: list[dict]) -> httpx.Response:
        self.variant_updates.extend(variants)
        for variant in variants:
            variant_id = variant["id"].rsplit("/", 1)[-1]
            self.prices[variant_id] = (variant["price"], None)
            self.skus[variant_id] = variant["inventoryItem"]["sku"]
        updated = [{"id": variant["id"]} for variant in variants]
        return httpx.Response(
            200, json={"data": {"productVariantsBulkUpdate": {"productVariants": updated, "userErrors": []}}}
        )

    def _delete(self, product_id: str) -> httpx.Response:
        self.products.pop(product_id, None)
        self.deleted.append(product_id)
        deleted = {"deletedProductId": f"gid://shopify/Product/{product_id}", "userErrors": []}
        return httpx.Response(200, json={"data": {"productDelete": deleted}})


WOO_INVALID_ID = {"code": "woocommerce_rest_product_invalid_id", "message": "Invalid ID.", "data": {"status": 404}}


class WooStore:
    """
    The WooCommerce REST API. `has(id)` / `lacks(id)` / `answers(id, response)` prepare
    GET /products/{id}; `calls` lists ("GET", id) and ("POST", None) in order.
    """

    def __init__(self, network):
        self.network = network
        self.calls: list[tuple[str, str | None]] = []
        self.created: list[str] = []
        self._next_id = 5000
        network.resolve("shop.example")
        network.answer("POST", WOO_PRODUCTS, self._create)

    @property
    def methods(self) -> list[str]:
        return [method for method, _ in self.calls]

    def answers(self, product_id: str, response: httpx.Response) -> None:
        def get(_request):
            self.calls.append(("GET", product_id))
            return response

        self.network.answer("GET", f"{WOO_PRODUCTS}/{product_id}", get)

    def has(self, product_id: str, price: str = "19.99", regular_price: str = "19.99", sale_price: str = "") -> None:
        self.answers(
            product_id,
            httpx.Response(
                200,
                json={
                    "id": int(product_id),
                    "name": "Widget",
                    "type": "simple",
                    "status": "publish",
                    "price": price,
                    "regular_price": regular_price,
                    "sale_price": sale_price,
                    "sku": "W-1",
                    "description": "",
                    "stock_quantity": None,
                    "tags": [],
                    "images": [],
                    "variations": [],
                },
            ),
        )

    def lacks(self, product_id: str) -> None:
        self.answers(product_id, httpx.Response(404, json=WOO_INVALID_ID))

    def _create(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(("POST", None))
        product_id = str(self._next_id)
        self._next_id += 1
        self.created.append(product_id)
        return httpx.Response(201, json={"id": int(product_id), "permalink": f"{WOO_STORE}/product/{product_id}"})


@pytest.fixture
def shopify_store(network):
    return ShopifyStore(network)


@pytest.fixture
def woo_store(network):
    return WooStore(network)


# ---------------------------------------------------------------------------
# The merchant's rows
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def merchant(db, tables, user_id):
    """Adds integrations, products and links (owned by `user_id` unless told otherwise)."""
    encrypt = importlib.import_module("core.encryption").encrypt_token

    async def add(row):
        db.add(row)
        await db.commit()
        return row

    async def integration(platform, store_url, secret, owner, status):
        return await add(
            tables.Integration(
                user_id=owner,
                platform=platform,
                store_url=store_url,
                status=status or tables.IntegrationStatus.ACTIVE,
                access_token_encrypted=encrypt(secret),
            )
        )

    async def shopify(owner=user_id, status=None):
        return await integration(tables.EcommercePlatform.SHOPIFY, SHOP, SHOPIFY_TOKEN, owner, status)

    async def woocommerce(owner=user_id, status=None):
        return await integration(tables.EcommercePlatform.WOOCOMMERCE, WOO_STORE, WOO_KEYS, owner, status)

    async def product(owner=user_id, name="Widget"):
        return await add(
            tables.Product(
                user_id=owner,
                name=name,
                sku=f"W-{uuid4().hex[:8]}",
                description="A widget",
                current_price=Decimal("19.99"),
            )
        )

    async def link(
        product, integration, external_product_id, external_variant_id=None, *, enabled=True, compare_at=None
    ):
        return await add(
            tables.ProductIntegrationLink(
                product_id=product.id,
                integration_id=integration.id,
                external_product_id=external_product_id,
                external_variant_id=external_variant_id,
                external_price=19.99,
                external_compare_at_price=compare_at,
                sync_enabled=enabled,
                last_price_pull_at=LONG_AGO,
            )
        )

    return SimpleNamespace(shopify=shopify, woocommerce=woocommerce, product=product, link=link)


@pytest.fixture
def links_of(session_factory, tables):
    """links_of(product) -> its links as the database has them now (read in a fresh session)."""
    link_table = tables.ProductIntegrationLink

    async def read(product):
        async with session_factory() as session:
            stmt = select(link_table).where(link_table.product_id == product.id)
            return list((await session.execute(stmt)).scalars().all())

    return read


@pytest.fixture
def service(db):
    return importlib.import_module("services.integration.product_sync_service").ProductSyncService(db)


def counts(result: dict) -> dict:
    """The bulk counters (None for a counter the result does not have)."""
    return {key: result.get(key) for key in ("pushed", "relinked", "skipped", "failed")}


def stale_link_untouched(link, external_product_id, external_variant_id=None) -> bool:
    return (link.external_product_id, link.external_variant_id, link.sync_enabled, link.last_price_pull_at) == (
        external_product_id,
        external_variant_id,
        False,
        LONG_AGO,
    )


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def product_sync_routes(real_application_modules):
    """api/v1/routes/product_sync.py, loaded from its file (not through the routes package)."""
    spec = importlib.util.spec_from_file_location("integration_security_product_sync_routes", ROUTE_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest_asyncio.fixture
async def api(product_sync_routes, session_factory, user_id):
    """A client for the two product-sync routers, mounted where main.py mounts them, logged in as `user_id`."""
    session_module = importlib.import_module("db.session")
    app = FastAPI()
    app.include_router(product_sync_routes.router, prefix="/api/v1")
    app.include_router(product_sync_routes.import_router, prefix="/api/v1")

    async def request_session():
        async with session_factory() as session:
            yield session

    # db.session.get_session itself: whatever name the route module imported it under.
    app.dependency_overrides[session_module.get_session] = request_session
    app.dependency_overrides[product_sync_routes.get_current_user] = lambda: SimpleNamespace(id=user_id)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url=BACKEND_URL) as client:
        yield client


# ---------------------------------------------------------------------------
# Enabled links
# ---------------------------------------------------------------------------


class TestEnabledLinks:
    async def test_a_linked_product_is_skipped_and_the_store_is_not_asked(
        self, service, merchant, shopify_store, network, user_id
    ):
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7")

        everything = await service.bulk_push_products(user_id)
        chosen = await service.bulk_push_products(user_id, product_ids=[product.id])

        assert everything == {"success": True, "message": "No products to push", "pushed": 0}
        assert counts(chosen) == {"pushed": 0, "relinked": 0, "skipped": 1, "failed": 0}
        assert chosen["details"][0]["message"] == "Product already linked"
        assert network.requests == []

    async def test_an_enabled_link_next_to_a_disabled_one_counts(
        self, service, merchant, shopify_store, network, links_of, user_id
    ):
        """Two variant links to one store, the disabled one stored first (what a lookup returning any one link may see)."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "6", enabled=False)
        await merchant.link(product, shopify, "42", "7")

        result = await service.bulk_push_products(user_id, product_ids=[product.id])

        assert counts(result) == {"pushed": 0, "relinked": 0, "skipped": 1, "failed": 0}
        assert network.requests == []
        assert sorted((link.external_variant_id, link.sync_enabled) for link in await links_of(product)) == [
            ("6", False),
            ("7", True),
        ]

    async def test_each_store_counts_its_own_links(
        self, service, merchant, shopify_store, woo_store, links_of, user_id
    ):
        """Linked to the Shopify store only: still pushed to the WooCommerce store, and Shopify is left alone."""
        shopify = await merchant.shopify()
        woo = await merchant.woocommerce()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7")

        result = await service.bulk_push_products(user_id)

        assert result.get("total_products") == 1
        assert counts(result) == {"pushed": 1, "relinked": 0, "skipped": 1, "failed": 0}
        assert shopify_store.calls == []
        assert woo_store.methods == ["POST"]
        links = {link.integration_id: link for link in await links_of(product)}
        assert links[woo.id].external_product_id == woo_store.created[0]
        assert (links[shopify.id].external_product_id, links[shopify.id].sync_enabled) == ("42", True)


# ---------------------------------------------------------------------------
# Disabled links: Shopify
# ---------------------------------------------------------------------------


class TestDisabledShopifyLink:
    async def test_the_store_still_has_the_product_so_the_link_is_re_enabled_and_nothing_created(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        shopify = await merchant.shopify()
        product = await merchant.product()
        stale = await merchant.link(product, shopify, "42", "7", enabled=False)
        shopify_store.products["42"] = ["7", "8"]

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 1, "relinked": 1, "skipped": 0, "failed": 0}, result
        assert shopify_store.kinds == ["fetch"]  # asked, and no productCreate
        [link] = await links_of(product)
        assert (link.id, link.external_product_id, link.external_variant_id) == (stale.id, "42", "7")
        assert link.sync_enabled is True
        assert link.last_price_pull_at > LONG_AGO
        assert result["details"][0]["action"] == "relinked"

    async def test_the_store_no_longer_has_the_product_so_it_is_pushed_and_the_stale_link_replaced(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        shopify = await merchant.shopify()
        product = await merchant.product()
        stale = await merchant.link(product, shopify, "42", "7", enabled=False)

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 1, "relinked": 0, "skipped": 0, "failed": 0}, result
        # Created only after Shopify said twice that product 42 does not exist; then priced (BUG-469).
        assert shopify_store.calls == [("fetch", "42"), ("check", "42"), ("create", None), ("update", "900")]
        [(new_product_id, new_variant_id)] = shopify_store.created
        assert shopify_store.prices[new_variant_id] == ("19.99", None)  # the product's current_price
        [link] = await links_of(product)  # replaced, not one more
        assert link.id == stale.id
        assert (link.external_product_id, link.external_variant_id) == (new_product_id, new_variant_id)
        assert link.sync_enabled is True
        assert link.last_price_pull_at > LONG_AGO
        assert link.external_price == 19.99
        assert result["details"][0]["action"] == "replaced"

    async def test_the_store_lost_the_product_and_refuses_the_new_one_so_the_stale_link_stays(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        """A productCreate that fails leaves the stale link as it was: nothing half done, and the push can be retried."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7", enabled=False)
        shopify_store.fail["create"] = httpx.Response(200, json={"errors": [{"message": "Invalid input"}]})

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 0, "relinked": 0, "skipped": 0, "failed": 1}, result
        assert result["details"][0]["error_code"] == "API_ERROR"
        assert shopify_store.kinds == ["fetch", "check", "create"]
        [link] = await links_of(product)
        assert stale_link_untouched(link, "42", "7")

    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(httpx.Response(500, text="Internal Server Error"), id="server-error"),
            pytest.param(
                httpx.Response(401, json={"errors": "[API] Invalid API key or access token"}), id="token-refused"
            ),
            pytest.param(
                httpx.Response(200, json={"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]}),
                id="throttled",
            ),
            pytest.param(
                httpx.Response(
                    200,
                    json={
                        "data": {"product": None},
                        "errors": [
                            {"message": "Access denied for product field.", "extensions": {"code": "ACCESS_DENIED"}}
                        ],
                    },
                ),
                id="access-denied-with-null-product",
            ),
            pytest.param(httpx.Response(200, json={"data": None}), id="no-data"),
            pytest.param(httpx.Response(200, text="<html>maintenance</html>"), id="not-json"),
            pytest.param(httpx.ConnectError("connection refused"), id="unreachable"),
        ],
    )
    async def test_no_clear_answer_creates_nothing_and_changes_nothing(
        self, service, merchant, shopify_store, links_of, user_id, failure
    ):
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7", enabled=False)
        shopify_store.fail["fetch"] = failure
        shopify_store.fail["check"] = failure

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 0, "relinked": 0, "skipped": 0, "failed": 1}, result
        assert result["details"][0]["error_code"] == "STORE_CHECK_FAILED"
        assert "create" not in shopify_store.kinds
        [link] = await links_of(product)
        assert stale_link_untouched(link, "42", "7")

    async def test_a_failed_fetch_and_a_store_that_then_has_the_product_creates_nothing(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        """The fetch failed, the second request found the product: no clear answer either way."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7", enabled=False)
        shopify_store.products["42"] = ["7"]
        shopify_store.fail["fetch"] = httpx.Response(503, text="Service Unavailable")

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 0, "relinked": 0, "skipped": 0, "failed": 1}, result
        assert result["details"][0]["error_code"] == "STORE_CHECK_FAILED"
        assert shopify_store.kinds[-1] == "check"
        assert "create" not in shopify_store.kinds
        [link] = await links_of(product)
        assert stale_link_untouched(link, "42", "7")

    async def test_the_store_has_the_product_but_not_the_linked_variant(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        """The product is there, so nothing is created; its variant 7 is not, so that link stays disabled."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7", enabled=False)
        shopify_store.products["42"] = ["8"]

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 0, "relinked": 0, "skipped": 0, "failed": 1}, result
        assert result["details"][0]["error_code"] == "VARIANT_NOT_FOUND"
        assert shopify_store.kinds == ["fetch"]
        [link] = await links_of(product)
        assert stale_link_untouched(link, "42", "7")

    async def test_only_the_variants_the_store_still_has_are_re_enabled(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "6", enabled=False)
        await merchant.link(product, shopify, "42", "7", enabled=False)
        shopify_store.products["42"] = ["7"]

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 1, "relinked": 1, "skipped": 0, "failed": 0}, result
        assert shopify_store.kinds == ["fetch"]
        assert sorted((link.external_variant_id, link.sync_enabled) for link in await links_of(product)) == [
            ("6", False),
            ("7", True),
        ]

    async def test_stale_links_to_two_store_products_one_still_there(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        """42 is still in the shop, 43 is gone: 42 is relinked and nothing is created."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7", enabled=False)
        await merchant.link(product, shopify, "43", "9", enabled=False)
        shopify_store.products["42"] = ["7"]

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 1, "relinked": 1, "skipped": 0, "failed": 0}, result
        assert "create" not in shopify_store.kinds
        assert {link.external_product_id: link.sync_enabled for link in await links_of(product)} == {
            "42": True,
            "43": False,
        }

    async def test_one_unclear_answer_is_enough_to_create_nothing(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        """43 is gone, but no clear answer came about 42, which may still be in the shop."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7", enabled=False)
        await merchant.link(product, shopify, "43", "9", enabled=False)
        shopify_store.broken.add("42")

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 0, "relinked": 0, "skipped": 0, "failed": 1}, result
        assert result["details"][0]["error_code"] == "STORE_CHECK_FAILED"
        assert ("check", "43") in shopify_store.calls
        assert "create" not in shopify_store.kinds
        links = {link.external_product_id: link for link in await links_of(product)}
        assert stale_link_untouched(links["42"], "42", "7")
        assert stale_link_untouched(links["43"], "43", "9")

    async def test_an_id_that_is_not_a_number_is_never_taken_for_gone(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "not-a-number", enabled=False)

        result = await service.bulk_push_products(user_id)

        assert result["details"][0]["error_code"] == "STORE_CHECK_FAILED"
        assert shopify_store.kinds == ["fetch"]  # and no second question, no productCreate
        [link] = await links_of(product)
        assert stale_link_untouched(link, "not-a-number")

    async def test_the_check_asks_the_api_version_the_fetch_asked(
        self, service, merchant, shopify_store, network, user_id, monkeypatch
    ):
        """The fetch and the check decide together: both on ShopifyService.API_VERSION, whatever it is."""
        shopify_service = importlib.import_module("services.integration.shopify_service").ShopifyService
        monkeypatch.setattr(shopify_service, "API_VERSION", "2026-01")
        newer = GRAPHQL_URL.replace("/2025-10/", "/2026-01/")
        network.answer("POST", newer, shopify_store._handle)
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7", enabled=False)

        await service.bulk_push_products(user_id)

        assert shopify_store.kinds[:2] == ["fetch", "check"]
        assert [str(request.url) for request in network.requests[:2]] == [newer, newer]

    async def test_credentials_that_cannot_be_read_send_nothing_and_create_nothing(
        self, service, merchant, db, network, links_of, user_id
    ):
        """No later try would work: the store is one to reconnect (BUG-012), not to check later."""
        shopify = await merchant.shopify()
        shopify.access_token_encrypted = b"not-a-fernet-token"
        db.add(shopify)
        await db.commit()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7", enabled=False)

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 0, "relinked": 0, "skipped": 0, "failed": 1}, result
        assert result["details"][0]["error_code"] == "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
        assert network.requests == []
        [link] = await links_of(product)
        assert stale_link_untouched(link, "42", "7")


# ---------------------------------------------------------------------------
# Disabled links: WooCommerce
# ---------------------------------------------------------------------------


class TestDisabledWooCommerceLink:
    async def test_the_store_still_has_the_product_so_the_link_is_re_enabled_and_nothing_created(
        self, service, merchant, woo_store, links_of, user_id
    ):
        woo = await merchant.woocommerce()
        product = await merchant.product()
        stale = await merchant.link(product, woo, "4711", enabled=False)
        woo_store.has("4711")

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 1, "relinked": 1, "skipped": 0, "failed": 0}, result
        assert woo_store.calls == [("GET", "4711")]
        [link] = await links_of(product)
        assert (link.id, link.external_product_id, link.sync_enabled) == (stale.id, "4711", True)
        assert link.last_price_pull_at > LONG_AGO

    async def test_the_store_says_invalid_id_so_it_is_pushed_and_the_stale_link_replaced(
        self, service, merchant, woo_store, links_of, user_id
    ):
        woo = await merchant.woocommerce()
        product = await merchant.product()
        stale = await merchant.link(product, woo, "4711", enabled=False)
        woo_store.lacks("4711")

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 1, "relinked": 0, "skipped": 0, "failed": 0}, result
        assert woo_store.calls == [("GET", "4711"), ("GET", "4711"), ("POST", None)]
        [link] = await links_of(product)
        assert link.id == stale.id
        assert (link.external_product_id, link.sync_enabled) == (woo_store.created[0], True)

    async def test_the_store_lost_the_product_and_the_new_one_fails_so_the_stale_link_stays(
        self, service, merchant, woo_store, network, links_of, user_id
    ):
        woo = await merchant.woocommerce()
        product = await merchant.product()
        await merchant.link(product, woo, "4711", enabled=False)
        woo_store.lacks("4711")
        network.answer("POST", WOO_PRODUCTS, httpx.Response(500, text="Internal Server Error"))

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 0, "relinked": 0, "skipped": 0, "failed": 1}, result
        assert result["details"][0]["error_code"] == "API_ERROR"
        [link] = await links_of(product)
        assert stale_link_untouched(link, "4711")

    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(
                httpx.Response(
                    404, json={"code": "rest_no_route", "message": "No route was found.", "data": {"status": 404}}
                ),
                id="no-rest-api-at-that-address",
            ),
            pytest.param(httpx.Response(404, text="<html>Not Found</html>"), id="a-proxys-404-page"),
            pytest.param(httpx.Response(401, json={"code": "woocommerce_rest_cannot_view"}), id="keys-refused"),
            pytest.param(httpx.Response(500, text="Internal Server Error"), id="server-error"),
        ],
    )
    async def test_an_answer_that_does_not_say_the_product_is_gone_creates_nothing(
        self, service, merchant, woo_store, links_of, user_id, answer
    ):
        woo = await merchant.woocommerce()
        product = await merchant.product()
        await merchant.link(product, woo, "4711", enabled=False)
        woo_store.answers("4711", answer)

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 0, "relinked": 0, "skipped": 0, "failed": 1}, result
        assert result["details"][0]["error_code"] == "STORE_CHECK_FAILED"
        assert "POST" not in woo_store.methods
        [link] = await links_of(product)
        assert stale_link_untouched(link, "4711")


# ---------------------------------------------------------------------------
# A relink takes the prices the store just gave
# ---------------------------------------------------------------------------


class TestARelinkRefreshesThePrices:
    """
    The store was asked for the product before the link was re-enabled, and its answer
    carries the prices. The relink used to keep external_price (and the compare-at price)
    from before the link was disabled: whatever the store charged since, the link said the
    old price, with last_price_pull_at moved to now as if it had just been read.
    """

    async def test_each_shopify_variant_link_gets_its_variants_prices(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "6", enabled=False, compare_at=29.0)
        await merchant.link(product, shopify, "42", "7", enabled=False)
        shopify_store.products["42"] = ["6", "7"]
        shopify_store.prices.update({"6": ("24.50", None), "7": ("25.00", "30.00")})

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 1, "relinked": 1, "skipped": 0, "failed": 0}, result
        assert shopify_store.kinds == ["fetch"]
        links = {link.external_variant_id: link for link in await links_of(product)}
        assert (links["6"].external_price, links["6"].external_compare_at_price) == (24.5, None)
        assert (links["7"].external_price, links["7"].external_compare_at_price) == (25.0, 30.0)
        assert all(link.sync_enabled and link.last_price_pull_at > LONG_AGO for link in links.values())

    async def test_a_shopify_link_without_a_variant_gets_the_products_price(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        """The product's price is its first variant's, as the pull sync stores it for such a link."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", enabled=False)
        shopify_store.products["42"] = ["7", "8"]
        shopify_store.prices.update({"7": ("22.00", "26.00"), "8": ("99.00", None)})

        await service.bulk_push_products(user_id)

        [link] = await links_of(product)
        assert (link.sync_enabled, link.external_price, link.external_compare_at_price) == (True, 22.0, 26.0)

    async def test_a_woocommerce_product_on_sale(self, service, merchant, woo_store, links_of, user_id):
        woo = await merchant.woocommerce()
        product = await merchant.product()
        await merchant.link(product, woo, "4711", enabled=False)
        woo_store.has("4711", price="21.00", regular_price="25.00", sale_price="21.00")

        result = await service.bulk_push_products(user_id)

        assert result["details"][0]["action"] == "relinked"
        [link] = await links_of(product)
        assert (link.sync_enabled, link.external_price, link.external_compare_at_price) == (True, 21.0, 25.0)
        assert link.last_price_pull_at > LONG_AGO

    async def test_a_woocommerce_variation_link_keeps_its_price(self, service, merchant, woo_store, links_of, user_id):
        """
        WooCommerce's product answer names its variations by id only, and its price is not
        the variation's: nothing is known about this link's price, so it is left as it was
        (and so is the time it was last read). The link is re-enabled all the same.
        """
        woo = await merchant.woocommerce()
        product = await merchant.product()
        await merchant.link(product, woo, "4711", "4712", enabled=False, compare_at=29.0)
        woo_store.has("4711", price="5.00", regular_price="5.00")

        result = await service.bulk_push_products(user_id)

        assert result["details"][0]["action"] == "relinked"
        [link] = await links_of(product)
        assert (link.sync_enabled, link.external_price, link.external_compare_at_price) == (True, 19.99, 29.0)
        assert link.last_price_pull_at == LONG_AGO

    async def test_a_store_answer_without_a_price_keeps_the_old_one(
        self, service, merchant, woo_store, links_of, user_id
    ):
        woo = await merchant.woocommerce()
        product = await merchant.product()
        await merchant.link(product, woo, "4711", enabled=False)
        woo_store.has("4711", price="", regular_price="")

        await service.bulk_push_products(user_id)

        [link] = await links_of(product)
        assert (link.sync_enabled, link.external_price, link.last_price_pull_at) == (True, 19.99, LONG_AGO)


# ---------------------------------------------------------------------------
# A Shopify push that stops halfway (BUG-469)
# ---------------------------------------------------------------------------

PRICE_REFUSED = httpx.Response(
    200,
    json={
        "data": {
            "productVariantsBulkUpdate": {
                "productVariants": None,
                "userErrors": [{"field": ["variants", "0", "price"], "message": "Price is invalid"}],
            }
        }
    },
)
DELETE_REFUSED = httpx.Response(
    200,
    json={"data": {"productDelete": {"deletedProductId": None, "userErrors": [{"message": "Product is locked"}]}}},
)


class TestAnItemTheStoreHasAlready:
    """Shopify has an item with the product's SKU, and nothing links the product to it (BUG-667)."""

    @pytest.mark.parametrize("stale", [False, True], ids=["no-link", "a-link-to-an-item-that-is-gone"])
    async def test_is_not_created_a_second_time(self, service, merchant, shopify_store, links_of, user_id, stale):
        shopify = await merchant.shopify()
        product = await merchant.product()
        if stale:
            await merchant.link(product, shopify, "42", "7", enabled=False)
        shopify_store.products["50"] = ["51"]
        shopify_store.skus["51"] = product.sku

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 0, "relinked": 0, "skipped": 0, "failed": 1}, result
        [detail] = result["details"]
        assert detail["error_code"] == "DUPLICATE_SKU"
        assert detail["error"] == f"An item with SKU '{product.sku}' already exists in Shopify: The store's widget"
        assert "create" not in shopify_store.kinds
        links = await links_of(product)
        assert [stale_link_untouched(link, "42", "7") for link in links] == ([True] if stale else [])


class TestShopifyPushThatStopsHalfway:
    """
    Shopify creates the product (productCreate), then refuses its price or SKU
    (productVariantsBulkUpdate). The product is deleted again and nothing is linked; when
    Shopify does not delete it either, the link is written all the same, so that the product
    left in the store is linked to the merchant's product and a later push does not create
    a second one. Either way the push is reported as failed.
    """

    async def test_the_product_is_deleted_again_and_nothing_is_linked(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        await merchant.shopify()
        product = await merchant.product()
        shopify_store.fail["update"] = PRICE_REFUSED

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 0, "relinked": 0, "skipped": 0, "failed": 1}, result
        [detail] = result["details"]
        assert (detail["error_code"], detail.get("link_id"), detail.get("external_product_id")) == (
            "VARIANT_UPDATE_FAILED",
            None,
            None,
        )
        assert shopify_store.calls == [("create", None), ("update", "900"), ("delete", "900")]
        assert shopify_store.deleted == ["900"] and "900" not in shopify_store.products
        assert await links_of(product) == []

    async def test_a_product_shopify_did_not_delete_is_linked_and_not_created_twice(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        await merchant.shopify()
        product = await merchant.product()
        shopify_store.fail["update"] = PRICE_REFUSED
        shopify_store.fail["delete"] = DELETE_REFUSED

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 0, "relinked": 0, "skipped": 0, "failed": 1}, result
        [detail] = result["details"]
        assert detail["error_code"] == "PRODUCT_INCOMPLETE"
        assert (detail["external_product_id"], detail["external_variant_id"]) == ("900", "901")
        [link] = await links_of(product)
        assert str(link.id) == detail["link_id"]
        assert (link.external_product_id, link.external_variant_id, link.sync_enabled) == ("900", "901", True)
        assert link.external_price is None  # what the store charges is not known: not the price that was refused

        again = await service.bulk_push_products(user_id, product_ids=[product.id])

        assert counts(again) == {"pushed": 0, "relinked": 0, "skipped": 1, "failed": 0}, again
        assert shopify_store.kinds.count("create") == 1

    async def test_a_stale_link_points_at_the_product_shopify_did_not_delete(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        shopify = await merchant.shopify()
        product = await merchant.product()
        stale = await merchant.link(product, shopify, "42", "7", enabled=False, compare_at=29.0)
        shopify_store.fail["update"] = PRICE_REFUSED
        shopify_store.fail["delete"] = DELETE_REFUSED

        result = await service.bulk_push_products(user_id)

        assert result["details"][0]["error_code"] == "PRODUCT_INCOMPLETE"
        # The last check: whether the shop still has the product the delete did not remove (it does).
        assert shopify_store.kinds == ["fetch", "check", "create", "update", "delete", "check"]
        [link] = await links_of(product)
        assert (link.id, link.external_product_id, link.external_variant_id) == (stale.id, "900", "901")
        assert (link.sync_enabled, link.external_price, link.external_compare_at_price) == (True, None, None)
        assert result["details"][0]["link_id"] == str(stale.id)

    async def test_a_stale_link_stays_when_the_new_product_was_deleted_again(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7", enabled=False)
        shopify_store.fail["update"] = PRICE_REFUSED

        result = await service.bulk_push_products(user_id)

        assert result["details"][0]["error_code"] == "VARIANT_UPDATE_FAILED"
        assert shopify_store.deleted == ["900"]
        [link] = await links_of(product)
        assert stale_link_untouched(link, "42", "7")

    async def test_a_product_pushed_to_shopify_is_priced_and_linked(
        self, service, merchant, shopify_store, links_of, user_id
    ):
        """The whole push, for contrast: created, priced at the product's price with its SKU, linked."""
        await merchant.shopify()
        product = await merchant.product()

        result = await service.bulk_push_products(user_id)

        assert counts(result) == {"pushed": 1, "relinked": 0, "skipped": 0, "failed": 0}, result
        assert shopify_store.calls == [("create", None), ("update", "900")]
        assert shopify_store.variant_updates == [
            {"id": "gid://shopify/ProductVariant/901", "price": "19.99", "inventoryItem": {"sku": product.sku}}
        ]
        [link] = await links_of(product)
        assert (link.external_product_id, link.external_variant_id, link.external_price) == ("900", "901", 19.99)
        assert result["details"][0]["action"] == "created"


# ---------------------------------------------------------------------------
# Two pushes of one product to one store at once
# ---------------------------------------------------------------------------


class AdvisoryLocks:
    """
    pg_advisory_xact_lock as Postgres runs it, for the sessions given to watch(): a key is
    held by one transaction at a time, from the statement until that transaction ends
    (COMMIT, ROLLBACK, or the session closing); a transaction that asks for a key another
    one holds waits until then, and one that holds it already gets it again at once. On
    SQLite the function returns at once (conftest.py), so the waiting is done here, before
    the statement is sent.

    `taken` lists (session name, key) as the keys are granted; `waited` the ones that were
    granted only after waiting for another transaction; `nested` the keys a session was
    granted while it still held another one; `waiting` names the sessions waiting now.
    """

    def __init__(self):
        self.taken: list[tuple[str, int]] = []
        self.waited: list[tuple[str, int]] = []
        self.nested: list[tuple[str, int]] = []
        self.waiting: set[str] = set()
        self._names: dict[object, str] = {}
        self._holders: dict[int, object] = {}
        self._freed: dict[int, asyncio.Event] = {}

    def watch(self, session, name: str):
        execute = session.execute
        owner = session.sync_session
        self._names[owner] = name

        async def execute_taking_locks(statement, params=None, *args, **kwargs):
            if isinstance(statement, TextClause) and "pg_advisory_xact_lock" in statement.text:
                key = params["key"]
                if self._holders.get(key, owner) is not owner:
                    self.waited.append((name, key))
                    self.waiting.add(name)
                    while self._holders.get(key, owner) is not owner:
                        await self._freed[key].wait()
                    self.waiting.discard(name)
                if self.held_by(session, but=key):
                    self.nested.append((name, key))
                if key not in self._holders:
                    self._holders[key] = owner
                    self._freed[key] = asyncio.Event()
                self.taken.append((name, key))
            return await execute(statement, params, *args, **kwargs)

        session.execute = execute_taking_locks
        event.listen(owner, "after_transaction_end", self._transaction_ended)
        return session

    def name_of(self, session) -> str:
        return self._names[session.sync_session]

    def held_by(self, session, but: int | None = None) -> list[int]:
        return [key for key, holder in self._holders.items() if holder is session.sync_session and key != but]

    def _transaction_ended(self, session, transaction):
        if transaction.parent is not None:
            return  # a flush's subtransaction or a savepoint: the transaction goes on
        for key in [key for key, holder in self._holders.items() if holder is session]:
            del self._holders[key]
            self._freed.pop(key).set()


class StoreGate:
    """
    Stops each push at its first request to the store (_store_product_state or
    _create_store_product, whichever it reaches first) until overlap() lets them go on.
    That lines two pushes up where they used to both decide to create, whatever the event
    loop would have run first.
    """

    def __init__(self, locks: AdvisoryLocks):
        self.locks = locks
        self.arrived: list[str] = []
        self._go = asyncio.Event()

    async def reached_store(self, service) -> None:
        name = self.locks.name_of(service.db)
        if name not in self.arrived:
            self.arrived.append(name)
            await self._go.wait()

    async def overlap(self, first_push, second_push) -> list:
        """
        Start the first push and let it run up to its first request to the store (holding
        whatever it has taken by then); start the second and let it run until it waits for
        a lock or reaches the store itself; then let both go on. Their results, in order.
        """
        first = asyncio.create_task(first_push)
        await self._until(lambda: self.arrived or first.done())
        assert self.arrived, f"the first push never reached the store, nothing was lined up: {first.result()}"
        second = asyncio.create_task(second_push)
        await self._until(lambda: len(self.arrived) == 2 or self.locks.waiting or second.done())
        self._go.set()
        return await asyncio.wait_for(asyncio.gather(first, second), timeout=60)

    @staticmethod
    async def _until(condition) -> None:
        async with asyncio.timeout(30):
            while not condition():
                await asyncio.sleep(0.001)


@pytest.fixture
def push_lock():
    return AdvisoryLocks()


@pytest.fixture
def store_gate(push_lock, monkeypatch):
    gate = StoreGate(push_lock)
    service_class = importlib.import_module("services.integration.product_sync_service").ProductSyncService
    for method_name in ("_store_product_state", "_create_store_product"):
        original = getattr(service_class, method_name, None)
        if original is None:
            continue  # overlap() fails then: no push reaches the store through the gate

        async def gated(self, *args, _original=original, **kwargs):
            await gate.reached_store(self)
            return await _original(self, *args, **kwargs)

        monkeypatch.setattr(service_class, method_name, gated)
    return gate


@pytest.fixture
def push_in_own_session(session_factory, tables, push_lock):
    """
    push(name, product, integration) -> (result, the locks its session still held when the
    push returned): push_product_to_store in a session of its own, as a request runs it.
    """
    service_class = importlib.import_module("services.integration.product_sync_service").ProductSyncService

    async def push(name, product, integration):
        async with session_factory() as session:
            push_lock.watch(session, name)
            result = await service_class(session).push_product_to_store(
                await session.get(tables.Product, product.id),
                await session.get(tables.Integration, integration.id),
            )
            return result, push_lock.held_by(session)

    return push


class TestTwoPushesAtOnce:
    async def test_a_product_the_store_lost_is_created_once(
        self, merchant, shopify_store, links_of, push_in_own_session, push_lock, store_gate
    ):
        """The reviewer's case: both pushes used to hear "gone" and both created (products 900 and 902)."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        stale = await merchant.link(product, shopify, "42", "7", enabled=False)

        [(first, _), (second, _)] = await store_gate.overlap(
            push_in_own_session("first", product, shopify), push_in_own_session("second", product, shopify)
        )

        assert (first.get("action"), second.get("action")) == ("replaced", "already_linked"), (first, second)
        # One question pair and one product created (and priced): the second push found the link the first one left.
        assert shopify_store.kinds == ["fetch", "check", "create", "update"]
        [(created, created_variant)] = shopify_store.created
        [link] = await links_of(product)
        assert (link.id, link.external_product_id, link.external_variant_id) == (stale.id, created, created_variant)
        assert link.sync_enabled is True
        [(_, key), (_, same_key)] = push_lock.taken
        assert push_lock.waited == [("second", key)]  # it waited for the first push, then decided
        assert key == same_key and -(2**63) <= key < 2**63  # one key per product and store, a Postgres bigint

    async def test_a_product_without_a_link_is_created_once(
        self, merchant, woo_store, links_of, push_in_own_session, push_lock, store_gate
    ):
        """The older path had the same race: no link, so both pushes created."""
        woo = await merchant.woocommerce()
        product = await merchant.product()

        [(first, _), (second, _)] = await store_gate.overlap(
            push_in_own_session("first", product, woo), push_in_own_session("second", product, woo)
        )

        assert (first.get("action"), second.get("action")) == ("created", "already_linked"), (first, second)
        assert woo_store.methods == ["POST"]
        [link] = await links_of(product)
        assert (link.external_product_id, link.sync_enabled) == (woo_store.created[0], True)
        assert [name for name, _ in push_lock.waited] == ["second"]

    async def test_a_push_decides_from_the_links_as_they_are_once_it_holds_the_lock(
        self, merchant, shopify_store, links_of, session_factory, tables, push_lock, push_in_own_session
    ):
        """
        This session loaded the stale link before another request replaced it. An
        AsyncSession keeps the values of rows it has loaded unless told otherwise: deciding
        from them would create a second product in place of the one just created.
        """
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7", enabled=False)
        service_class = importlib.import_module("services.integration.product_sync_service").ProductSyncService

        async with session_factory() as later:
            push_lock.watch(later, "later")
            [seen] = (await later.execute(select(tables.ProductIntegrationLink))).scalars().all()
            assert seen.sync_enabled is False
            first, _ = await push_in_own_session("first", product, shopify)
            result = await service_class(later).push_product_to_store(
                await later.get(tables.Product, product.id),
                await later.get(tables.Integration, shopify.id),
            )

        assert (first.get("action"), result.get("action")) == ("replaced", "already_linked"), result
        assert shopify_store.kinds == ["fetch", "check", "create", "update"]
        [link] = await links_of(product)
        assert link.external_product_id == shopify_store.created[0][0]

    @pytest.mark.parametrize(
        ("situation", "outcome"),
        [
            ("linked", "already_linked"),
            ("store-still-has-it", "relinked"),
            ("store-lost-it", "replaced"),
            ("no-link", "created"),
            ("store-unclear", "STORE_CHECK_FAILED"),
            ("create-refused", "API_ERROR"),
            ("crash", "PUSH_FAILED"),
        ],
    )
    async def test_the_lock_is_let_go_whatever_the_outcome(
        self, merchant, shopify_store, push_in_own_session, push_lock, monkeypatch, situation, outcome
    ):
        """Taken on every path, also those that create nothing, and let go before the push returns, also when it fails."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        if situation == "linked":
            await merchant.link(product, shopify, "42", "7")
        elif situation in ("store-still-has-it", "store-lost-it", "store-unclear"):
            await merchant.link(product, shopify, "42", "7", enabled=False)
        if situation == "store-still-has-it":
            shopify_store.products["42"] = ["7"]
        elif situation == "store-unclear":
            shopify_store.broken.add("42")
        elif situation == "create-refused":
            shopify_store.fail["create"] = httpx.Response(200, json={"errors": [{"message": "Invalid input"}]})
        elif situation == "crash":
            service_class = importlib.import_module("services.integration.product_sync_service").ProductSyncService

            async def crash(*_args, **_kwargs):
                raise RuntimeError("the database went away")

            monkeypatch.setattr(service_class, "_get_existing_link", crash)

        result, still_held = await push_in_own_session("first", product, shopify)

        assert result.get("action", result.get("error_code")) == outcome, result
        assert [name for name, _ in push_lock.taken] == ["first"]
        assert still_held == []

    async def test_a_bulk_run_holds_one_lock_at_a_time(
        self, merchant, shopify_store, woo_store, session_factory, push_lock, user_id
    ):
        """
        Each product and store is locked, and let go before the next: a bulk run that kept
        the locks of earlier products could wait for a run that waits for it (deadlock).
        """
        shopify = await merchant.shopify()
        await merchant.woocommerce()
        first = await merchant.product(name="First")
        second = await merchant.product(name="Second")
        await merchant.link(first, shopify, "42", "7")  # already linked: nothing written
        # The second product's productCreate is refused: nothing written either.
        shopify_store.fail["create"] = httpx.Response(200, json={"errors": [{"message": "Invalid input"}]})
        service_class = importlib.import_module("services.integration.product_sync_service").ProductSyncService

        async with session_factory() as session:
            push_lock.watch(session, "bulk")
            result = await service_class(session).bulk_push_products(user_id, product_ids=[first.id, second.id])
            still_held = push_lock.held_by(session)

        assert counts(result) == {"pushed": 2, "relinked": 0, "skipped": 1, "failed": 1}, result
        assert len({key for _, key in push_lock.taken}) == len(push_lock.taken) == 4  # a key per product and store
        assert push_lock.nested == []
        assert still_held == []


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------


class TestBulkRoute:
    async def test_integration_id_is_honoured(self, api, merchant, shopify_store, woo_store, links_of):
        await merchant.shopify()
        woo = await merchant.woocommerce()
        product = await merchant.product()

        response = await api.post("/api/v1/products/sync/bulk", json={"integration_id": str(woo.id)})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["total_integrations"], body["pushed"], body["failed"]) == (1, 1, 0)
        assert shopify_store.calls == []  # the other store is not touched
        assert woo_store.methods == ["POST"]
        assert [link.integration_id for link in await links_of(product)] == [woo.id]

    async def test_another_users_integration_is_not_found_and_nothing_is_sent(
        self, api, merchant, shopify_store, woo_store, network, links_of
    ):
        await merchant.woocommerce()  # the caller's own store
        someone_elses = await merchant.shopify(owner=uuid4())
        product = await merchant.product()

        response = await api.post("/api/v1/products/sync/bulk", json={"integration_id": str(someone_elses.id)})

        assert response.status_code == 404
        assert response.json() == {"detail": "Integration not found"}
        assert network.requests == []
        assert await links_of(product) == []

    async def test_an_unknown_integration_is_not_found(self, api, merchant, woo_store, network):
        await merchant.woocommerce()
        await merchant.product()

        response = await api.post("/api/v1/products/sync/bulk", json={"integration_id": str(uuid4())})

        assert response.status_code == 404
        assert network.requests == []

    @pytest.mark.parametrize("status_name", ["ERROR", "PAUSED", "DISCONNECTED"])
    async def test_an_inactive_integration_is_refused(
        self, api, merchant, tables, shopify_store, woo_store, network, links_of, status_name
    ):
        await merchant.woocommerce()
        inactive = await merchant.shopify(status=getattr(tables.IntegrationStatus, status_name))
        product = await merchant.product()

        response = await api.post("/api/v1/products/sync/bulk", json={"integration_id": str(inactive.id)})

        assert response.status_code == 400
        assert "not active" in response.json()["detail"]
        assert network.requests == []
        assert await links_of(product) == []

    async def test_without_a_body_every_active_store_is_used(self, api, merchant, shopify_store, woo_store, links_of):
        shopify = await merchant.shopify()
        woo = await merchant.woocommerce()
        product = await merchant.product()

        response = await api.post("/api/v1/products/sync/bulk")

        assert response.status_code == 200, response.text
        assert (response.json()["total_integrations"], response.json()["pushed"]) == (2, 2)
        assert {link.integration_id for link in await links_of(product)} == {shopify.id, woo.id}


class TestSingleProductRoute:
    async def test_syncing_a_product_with_a_disabled_link_relinks_it(self, api, merchant, shopify_store, links_of):
        """It used to answer "Product already linked" and leave the link disabled."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7", enabled=False)
        shopify_store.products["42"] = ["7"]

        response = await api.post(f"/api/v1/products/{product.id}/sync", json={"integration_id": str(shopify.id)})

        assert response.status_code == 200, response.text
        [item] = response.json()["results"]
        assert (item["success"], item["action"]) == (True, "relinked")
        assert "create" not in shopify_store.kinds
        [link] = await links_of(product)
        assert link.sync_enabled is True


class TestRouteModule:
    def test_the_routes_take_their_session_from_get_session(self, product_sync_routes):
        """BUG-060: the project's dependency is db.session.get_session (get_db is only an alias of it)."""
        get_session = importlib.import_module("db.session").get_session
        assert not hasattr(product_sync_routes, "get_db")
        routes = [*product_sync_routes.router.routes, *product_sync_routes.import_router.routes]
        for route in routes:
            assert get_session in {dependency.call for dependency in route.dependant.dependencies}, route.path

    async def test_the_sync_status_of_a_linked_product(self, api, merchant):
        """It read link.last_synced_at, which ProductIntegrationLink does not have: a 500 for every linked product."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7")

        response = await api.get(f"/api/v1/products/{product.id}/sync-status")

        assert response.status_code == 200, response.text
        [link] = response.json()["links"]
        assert (link["external_product_id"], link["sync_enabled"]) == ("42", True)
        assert link["last_synced_at"] == LONG_AGO.isoformat()


# ---------------------------------------------------------------------------
# GET /products/{id}/sync-status: links the store no longer has (BUG-473)
# ---------------------------------------------------------------------------


async def sync_status_of(api, product) -> dict:
    response = await api.get(f"/api/v1/products/{product.id}/sync-status")
    assert response.status_code == 200, response.text
    return response.json()


def link_states(body: dict) -> dict:
    """(integration_id, external_variant_id) -> (sync_enabled, status) of each link the answer lists."""
    return {
        (link["integration_id"], link["external_variant_id"]): (link["sync_enabled"], link["status"])
        for link in body["links"]
    }


def offered(body: dict) -> list[str]:
    """The integration ids the answer offers to push the product to."""
    return [store["integration_id"] for store in body["available_integrations"]]


def listed_link(link, integration, store_url: str, platform: str, *, status: str) -> dict:
    """A link as the answer lists it: every field it always had, and its status."""
    return {
        "link_id": str(link.id),
        "integration_id": str(integration.id),
        "platform": platform,
        "store_url": store_url,
        "integration_status": "active",
        "external_product_id": link.external_product_id,
        "external_variant_id": link.external_variant_id,
        "sync_enabled": link.sync_enabled,
        "status": status,
        "last_synced_at": LONG_AGO.isoformat(),
        "external_price": 19.99,
        "currency": None,  # the store has not said it
    }


class TestSyncStatus:
    """
    A full sync disables the link of a product it did not see in the store, and a
    products/delete webhook disables the links it names: such a link no longer links the
    product to its store. The status listed it like an enabled one, and every link, enabled
    or not, kept its store out of available_integrations. So the Store Sync card showed the
    product as synced to a store that did not have it, and offered no push to that store.

    Each link now says whether it is "active" or "not_found" (sync_enabled is unchanged),
    has_active_links says whether any link is active (has_links still counts every link),
    and an active store with no enabled link for the product is offered: a push to it
    relinks the product the store still has, or pushes it again, never twice (BUG-461).
    """

    async def test_the_links_come_oldest_first(self, api, merchant, db):
        """The query named no order: PostgreSQL moves a changed row, so the card's rows could change places."""
        shopify, product = await merchant.shopify(), await merchant.product()
        newer = await merchant.link(product, shopify, "42", "7")
        older = await merchant.link(product, shopify, "42", "8")
        newer.created_at, older.created_at = LONG_AGO, LONG_AGO - timedelta(days=1)
        await db.commit()

        body = await sync_status_of(api, product)

        assert [link["external_variant_id"] for link in body["links"]] == ["8", "7"]

    async def test_an_enabled_link_is_active_and_its_store_is_not_offered(self, api, merchant, network):
        shopify = await merchant.shopify()
        product = await merchant.product()
        link = await merchant.link(product, shopify, "42", "7")

        body = await sync_status_of(api, product)

        # Every key the answer always had, has_active_links and unlinked_items (test_unlinked_items.py).
        assert body == {
            "product_id": str(product.id),
            "product_name": "Widget",
            "has_links": True,
            "has_active_links": True,
            "links": [listed_link(link, shopify, SHOP, "shopify", status="active")],
            "available_integrations": [],
            "unlinked_items": [],
        }
        assert network.requests == []  # the status asks no store

    async def test_a_disabled_link_is_not_found_and_its_store_is_offered(self, api, merchant, network):
        shopify = await merchant.shopify()
        product = await merchant.product()
        link = await merchant.link(product, shopify, "42", "7", enabled=False)

        body = await sync_status_of(api, product)

        assert body["available_integrations"] == [
            {"integration_id": str(shopify.id), "platform": "shopify", "store_url": SHOP}
        ]
        # Still listed, with every field it had: the card shows what the store no longer has.
        assert body["links"] == [listed_link(link, shopify, SHOP, "shopify", status="not_found")]
        assert (body["has_links"], body["has_active_links"]) == (True, False)
        assert network.requests == []

    async def test_a_woocommerce_link_the_store_no_longer_has(self, api, merchant):
        woo = await merchant.woocommerce()
        product = await merchant.product()
        link = await merchant.link(product, woo, "5001", enabled=False)

        body = await sync_status_of(api, product)

        assert offered(body) == [str(woo.id)]
        assert body["links"] == [listed_link(link, woo, WOO_STORE, "woocommerce", status="not_found")]

    async def test_an_active_link_to_one_store_and_a_not_found_one_to_another(self, api, merchant):
        shopify = await merchant.shopify()
        woo = await merchant.woocommerce()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7")
        await merchant.link(product, woo, "5001", enabled=False)

        body = await sync_status_of(api, product)

        assert offered(body) == [str(woo.id)]
        assert link_states(body) == {
            (str(shopify.id), "7"): (True, "active"),
            (str(woo.id), None): (False, "not_found"),
        }
        assert (body["has_links"], body["has_active_links"]) == (True, True)

    async def test_a_store_with_an_active_and_a_not_found_variant_link_is_not_offered(self, api, merchant):
        """A push to it answers "already linked" and sends nothing: an enabled link still links the product."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7")
        await merchant.link(product, shopify, "42", "8", enabled=False)

        body = await sync_status_of(api, product)

        assert link_states(body) == {
            (str(shopify.id), "7"): (True, "active"),
            (str(shopify.id), "8"): (False, "not_found"),
        }
        assert body["has_active_links"] is True
        assert offered(body) == []

    async def test_a_store_whose_links_are_all_disabled_is_offered_once(self, api, merchant):
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7", enabled=False)
        await merchant.link(product, shopify, "42", "8", enabled=False)

        body = await sync_status_of(api, product)

        assert offered(body) == [str(shopify.id)]
        assert link_states(body) == {
            (str(shopify.id), "7"): (False, "not_found"),
            (str(shopify.id), "8"): (False, "not_found"),
        }
        assert body["has_active_links"] is False

    @pytest.mark.parametrize("status_name", ["ERROR", "PAUSED", "DISCONNECTED"])
    async def test_a_store_that_is_not_active_is_not_offered(self, api, merchant, tables, status_name):
        """POST /products/{id}/sync refuses a store that is not active: offering it would only fail."""
        inactive = await merchant.shopify(status=getattr(tables.IntegrationStatus, status_name))
        product = await merchant.product()
        await merchant.link(product, inactive, "42", "7", enabled=False)

        body = await sync_status_of(api, product)

        assert link_states(body) == {(str(inactive.id), "7"): (False, "not_found")}
        assert offered(body) == []

    async def test_a_product_without_links(self, api, merchant):
        woo = await merchant.woocommerce()
        product = await merchant.product()

        body = await sync_status_of(api, product)

        assert body["links"] == []
        assert (body["has_links"], body["has_active_links"]) == (False, False)
        assert offered(body) == [str(woo.id)]

    async def test_another_users_product_is_not_found(self, api, merchant):
        shopify = await merchant.shopify()
        product = await merchant.product(owner=uuid4())
        await merchant.link(product, shopify, "42", "7", enabled=False)

        response = await api.get(f"/api/v1/products/{product.id}/sync-status")

        assert response.status_code == 404
        assert response.json() == {"detail": "Product not found"}

    async def test_the_offered_push_relinks_the_product_the_store_still_has(self, api, merchant, shopify_store):
        """What the card does for a not-found link: push to the store offered, then read the status again."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        stale = await merchant.link(product, shopify, "42", "7", enabled=False)
        shopify_store.products["42"] = ["7"]  # the sync had missed it: the store still has it

        [store] = (await sync_status_of(api, product))["available_integrations"]
        response = await api.post(
            f"/api/v1/products/{product.id}/sync", json={"integration_id": store["integration_id"]}
        )

        assert response.status_code == 200, response.text
        [item] = response.json()["results"]
        assert (item["success"], item["action"]) == (True, "relinked")
        assert "create" not in shopify_store.kinds
        after = await sync_status_of(api, product)
        assert link_states(after) == {(str(shopify.id), "7"): (True, "active")}
        assert after["links"][0]["link_id"] == str(stale.id)
        assert after["available_integrations"] == []

    async def test_an_offered_push_without_a_clear_store_answer_changes_nothing(
        self, api, merchant, shopify_store, links_of
    ):
        """The store cannot say whether it has the product: nothing is created, and the store is still offered."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7", enabled=False)
        access_denied = httpx.Response(
            200,
            json={
                "data": {"product": None},
                "errors": [{"message": "Access denied for product field.", "extensions": {"code": "ACCESS_DENIED"}}],
            },
        )
        shopify_store.fail["fetch"] = access_denied
        shopify_store.fail["check"] = access_denied

        response = await api.post(f"/api/v1/products/{product.id}/sync", json={"integration_id": str(shopify.id)})

        assert response.status_code == 200, response.text
        [item] = response.json()["results"]
        assert (item["success"], item["error_code"]) == (False, "STORE_CHECK_FAILED")
        assert "create" not in shopify_store.kinds
        [link] = await links_of(product)
        assert stale_link_untouched(link, "42", "7")
        after = await sync_status_of(api, product)
        assert offered(after) == [str(shopify.id)]  # still offered: the push can be tried again
        assert link_states(after) == {(str(shopify.id), "7"): (False, "not_found")}


# ---------------------------------------------------------------------------
# DELETE /products/{id}/link/{integration_id}?link_id=: the link a row of the card shows
# ---------------------------------------------------------------------------


async def unlink(api, product, integration, link=None) -> httpx.Response:
    """The unlink route, naming `link` with link_id when one is given."""
    params = {"link_id": str(link.id)} if link is not None else None
    return await api.delete(f"/api/v1/products/{product.id}/link/{integration.id}", params=params)


class TestUnlinkOneLink:
    """
    A product has one link per variant to a store, and the Store Sync card lists every link
    with its own Unlink button, an active link next to a "Not found in store" one included.
    The route deleted whichever of the product's links to the store the database returned
    first: Unlink on a not-found row could delete the active link next to it, so prices
    stopped reaching that variant. A push that replaced a product the store had lost
    repoints one stale link and leaves the others not found; deleting the repointed one had
    the store offered again, and its next push created a second store product.

    link_id names the one link to delete: only that link, and only when it is this
    product's link to this store. Without it the route does what it did.
    """

    async def test_the_not_found_link_named_is_deleted_and_the_active_one_kept(self, api, merchant, links_of):
        shopify = await merchant.shopify()
        product = await merchant.product()
        active = await merchant.link(product, shopify, "42", "7")  # the one the database returns first
        gone = await merchant.link(product, shopify, "42", "8", enabled=False)

        response = await unlink(api, product, shopify, gone)

        assert response.status_code == 200, response.text
        assert [link.id for link in await links_of(product)] == [active.id]
        assert response.json() == {
            "success": True,
            "message": "Product unlinked from store",
            "product_id": str(product.id),
            "integration_id": str(shopify.id),
            "link_id": str(gone.id),
        }
        body = await sync_status_of(api, product)
        assert link_states(body) == {(str(shopify.id), "7"): (True, "active")}
        assert offered(body) == []  # still linked: nothing to push

    async def test_the_active_link_named_is_deleted_and_the_not_found_one_kept(self, api, merchant, links_of):
        shopify = await merchant.shopify()
        product = await merchant.product()
        gone = await merchant.link(product, shopify, "42", "8", enabled=False)  # the one the database returns first
        active = await merchant.link(product, shopify, "42", "7")

        response = await unlink(api, product, shopify, active)

        assert response.status_code == 200, response.text
        assert [link.id for link in await links_of(product)] == [gone.id]
        assert response.json()["link_id"] == str(active.id)
        body = await sync_status_of(api, product)
        assert link_states(body) == {(str(shopify.id), "8"): (False, "not_found")}
        assert offered(body) == [str(shopify.id)]

    async def test_the_row_a_replaced_product_leaves_is_cleared_and_nothing_is_created_twice(
        self, api, merchant, shopify_store, links_of
    ):
        """The card's push replaces a product the store lost, then Unlink on the not-found row left behind."""
        shopify = await merchant.shopify()
        product = await merchant.product()
        await merchant.link(product, shopify, "42", "7", enabled=False)
        await merchant.link(product, shopify, "42", "8", enabled=False)
        # The store has no product 42: it answers null for it.

        pushed = await api.post(f"/api/v1/products/{product.id}/sync", json={"integration_id": str(shopify.id)})
        [item] = pushed.json()["results"]
        assert (item["success"], item["action"]) == (True, "replaced")
        after_push = await sync_status_of(api, product)
        [leftover] = [link for link in after_push["links"] if link["status"] == "not_found"]
        assert offered(after_push) == []

        response = await api.delete(
            f"/api/v1/products/{product.id}/link/{shopify.id}", params={"link_id": leftover["link_id"]}
        )

        assert response.status_code == 200, response.text
        [kept] = await links_of(product)
        assert (str(kept.id), kept.sync_enabled, kept.external_product_id) == (item["link_id"], True, "900")
        assert response.json()["link_id"] == leftover["link_id"]
        after = await sync_status_of(api, product)
        assert link_states(after) == {(str(shopify.id), "901"): (True, "active")}
        assert offered(after) == []  # so the card offers no second push
        assert shopify_store.created == [("900", "901")]

    async def test_a_link_to_another_store_is_not_found_and_nothing_is_deleted(self, api, merchant, links_of):
        shopify = await merchant.shopify()
        woo = await merchant.woocommerce()
        product = await merchant.product()
        shopify_link = await merchant.link(product, shopify, "42", "7")
        woo_link = await merchant.link(product, woo, "5001", enabled=False)

        response = await unlink(api, product, shopify, woo_link)

        assert response.status_code == 404
        assert response.json() == {"detail": "Link not found"}
        assert {link.id for link in await links_of(product)} == {shopify_link.id, woo_link.id}

    async def test_a_link_of_another_product_is_not_found_and_nothing_is_deleted(self, api, merchant, links_of):
        shopify = await merchant.shopify()
        product = await merchant.product()
        other = await merchant.product(name="Gadget")
        own = await merchant.link(product, shopify, "42", "7")
        others = await merchant.link(other, shopify, "43", "9")

        response = await unlink(api, product, shopify, others)

        assert response.status_code == 404
        assert response.json() == {"detail": "Link not found"}
        assert [link.id for link in await links_of(product)] == [own.id]
        assert [link.id for link in await links_of(other)] == [others.id]

    async def test_another_users_product_is_not_found_and_nothing_is_deleted(self, api, merchant, links_of):
        shopify = await merchant.shopify()
        product = await merchant.product(owner=uuid4())
        link = await merchant.link(product, shopify, "42", "7")

        response = await unlink(api, product, shopify, link)

        assert response.status_code == 404
        assert response.json() == {"detail": "Product not found"}
        assert [kept.id for kept in await links_of(product)] == [link.id]

    async def test_a_link_id_that_is_not_a_uuid_is_refused_and_nothing_is_deleted(self, api, merchant, links_of):
        shopify = await merchant.shopify()
        product = await merchant.product()
        link = await merchant.link(product, shopify, "42", "7")

        response = await api.delete(f"/api/v1/products/{product.id}/link/{shopify.id}", params={"link_id": "7"})

        assert response.status_code == 422
        assert [kept.id for kept in await links_of(product)] == [link.id]

    async def test_without_link_id_the_products_link_to_the_store_is_deleted(self, api, merchant, links_of):
        """A caller that names no link, as before: the answer only gains link_id, the link it deleted."""
        shopify = await merchant.shopify()
        woo = await merchant.woocommerce()
        product = await merchant.product()
        link = await merchant.link(product, shopify, "42", "7")
        woo_link = await merchant.link(product, woo, "5001")

        response = await unlink(api, product, shopify)

        assert response.status_code == 200, response.text
        assert response.json() == {
            "success": True,
            "message": "Product unlinked from store",
            "product_id": str(product.id),
            "integration_id": str(shopify.id),
            "link_id": str(link.id),
        }
        assert [kept.id for kept in await links_of(product)] == [woo_link.id]

    async def test_without_link_id_a_product_not_linked_to_the_store_is_not_found(self, api, merchant):
        shopify = await merchant.shopify()
        product = await merchant.product()

        response = await unlink(api, product, shopify)

        assert response.status_code == 404
        assert response.json() == {"detail": "Link not found"}
