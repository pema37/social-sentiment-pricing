"""
Requests to a merchant's store connect only to an address that was checked for them.

They carry the merchant's WooCommerce API keys or Shopify access token, and the host of a
WooCommerce store is whatever the merchant typed. RetryableClient used to check a store URL
by looking its host up (core.url_validation) and then let httpx connect, and httpx looked
the host up again: a DNS server that answered the check with a public address and the
connection with an internal one received the request, keys included (BUGS.md BUG-343,
"Remaining"). The WooCommerce product push had the same gap with a client of its own.

Now every such request goes through core.safe_fetch.PinnedTransport
(http_client.store_api_client): one lookup, refused unless every address is public, sent
to one of those addresses with the name in the Host header and in TLS SNI.

What the tests see (conftest.py): lookups are answered from a table, and every request
PinnedTransport sends reaches the `network` mock (core.safe_fetch._wire_transport, the
seam core/safe_fetch.py documents) as it would leave: for an address, with a Host header
and an SNI name, all recorded in network.connections. A client that is not pinned is
recorded too; with network.unpinned_clients_resolve it looks the host up again when it
"connects", as httpx does, so a test shows where such a second lookup would send it.

Every WooCommerceService operation, both product pushes and the ShopifyService operations
are run against an ordinary store (the same requests and results as before, each one
pinned), with a resolver that answers a public address first and 127.0.0.1 afterwards, with
a host that has one internal address among public ones (or, for WooCommerce, none at all),
and with a store that redirects (to an internal address, or to a Location that is not read).
"""

import asyncio
import base64
import importlib
import json
import logging
import socket
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from .conftest import PUBLIC_IP, Connection

HOST = "shop.example"
STORE = f"https://{HOST}"
PRODUCTS_URL = f"{STORE}/wp-json/wc/v3/products"
WEBHOOKS_URL = f"{STORE}/wp-json/wc/v3/webhooks"
WEBHOOK_LIST = f"{WEBHOOKS_URL}?per_page=100&page=1"
KEYS = "ck_0123456789:cs_0123456789"
# fetch_product_sales_data's only page for 2026-11-01 to 2026-11-30: 14 hours and a second more on both sides.
ORDERS_PAGE = str(
    httpx.URL(
        f"{STORE}/wp-json/wc/v3/orders",
        params={
            "product": 42,
            "status": "any",
            "after": "2026-10-31T09:59:59",
            "before": "2026-11-30T14:00:01",
            "dates_are_gmt": "true",
            "orderby": "id",
            "order": "asc",
            "per_page": 100,
            "_fields": "id,status,date_created_gmt,date_paid_gmt,currency,line_items",
            "offset": 0,
        },
    )
)
WOO_ORDER = {
    "id": 1,
    "status": "completed",
    "date_created_gmt": "2026-11-15T10:00:00",
    "date_paid_gmt": "2026-11-15T10:00:00",
    "currency": "USD",
    "line_items": [{"product_id": 42, "variation_id": 0, "quantity": 2, "subtotal": "39.98"}],
}
WOO_CALLBACK = "https://api.actualprice.test/api/v1/webhooks/woocommerce/1"

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN = "shpat_the_merchants_access_token"
SHOPIFY_CALLBACK = "https://api.actualprice.test/api/v1/webhooks/shopify/1"

LOOPBACK = "127.0.0.1"
INTERNAL = "10.0.0.5"
OTHER_PUBLIC_IP = "93.184.216.35"

NOT_ALLOWED = "Store URL is not allowed. Check the store address."  # woocommerce_service.ERROR_URL_NOT_ALLOWED
UNREACHABLE = "Could not reach the store"
STORE_ERROR = "The store returned an error"
REFUSED = "Store URL is not allowed"  # str(StoreUrlNotAllowedError), which some Shopify results carry
ANSWER_REFUSED = "The store's answer was refused"  # str(StoreAnswerRefusedError)
# shopify_webhooks.WEBHOOK_HTTP_ERROR: register_webhooks' error for an answer with an HTTP error
# status, a redirect included (BUG-490 follow-up: it was str() of httpx's HTTPStatusError,
# which names the redirect's Location).
SHOPIFY_HTTP_ERROR = "Shopify answered the request with an HTTP error"

# A Location httpx is not allowed to read (a host longer than any host name):
# PinnedTransport refuses the answer.
UNREADABLE_LOCATION = "https://" + "a" * 300 + ".example/wp-json/wc/v3/products"


def pinned(host: str) -> Connection:
    """A request sent to the address the host was checked for, with the host's name as Host header and as SNI."""
    return Connection(PUBLIC_IP, host, host, pinned=True)


def redirect(location: str) -> httpx.Response:
    return httpx.Response(302, headers=[(b"Location", location.encode("ascii"))])


def woo_product(price: str) -> dict:
    return {"id": 42, "name": "Widget", "sku": "W-1", "price": price, "type": "simple"}


class WooStore:
    """An ordinary WooCommerce store at shop.example: one product, whose price a PUT changes."""

    def __init__(self, network):
        self.price = "19.99"
        network.answer("GET", f"{PRODUCTS_URL}?per_page=1", httpx.Response(200, json=[]))
        network.answer(
            "GET",
            f"{PRODUCTS_URL}?per_page=100&page=1",
            httpx.Response(200, json=[woo_product("19.99")], headers={"X-WP-TotalPages": "1"}),
        )
        network.answer("GET", f"{PRODUCTS_URL}/42", lambda _request: httpx.Response(200, json=woo_product(self.price)))
        network.answer("PUT", f"{PRODUCTS_URL}/42", self._put)
        network.answer("GET", WEBHOOK_LIST, httpx.Response(200, json=[], headers={"X-WP-TotalPages": "1"}))
        network.answer("GET", ORDERS_PAGE, httpx.Response(200, json=[WOO_ORDER], headers={"X-WP-Total": "1"}))
        network.answer("POST", WEBHOOKS_URL, httpx.Response(201, json={"id": 7}))
        network.answer("DELETE", f"{WEBHOOKS_URL}/1?force=true", httpx.Response(200, json={"id": 1}))
        network.answer("DELETE", f"{WEBHOOKS_URL}/2?force=true", httpx.Response(200, json={"id": 2}))
        network.answer("POST", PRODUCTS_URL, httpx.Response(201, json={"id": 42, "permalink": f"{STORE}/p/widget"}))

    def _put(self, request: httpx.Request) -> httpx.Response:
        self.price = json.loads(request.content)["regular_price"]
        return httpx.Response(200, json=woo_product(self.price))


class Shop:
    """An ordinary Shopify shop's Admin GraphQL API (the answer to every POST): one product, whose price the bulk update changes."""

    def __init__(self):
        self.price = "19.99"

    def _product(self) -> dict:
        variant = {"id": "gid://shopify/ProductVariant/7", "title": "Default", "price": self.price, "sku": "W-1"}
        return {"id": "gid://shopify/Product/42", "title": "Widget", "variants": {"edges": [{"node": variant}]}}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        query, variables = body["query"], body.get("variables") or {}
        if "productVariantsBulkUpdate" in query:
            self.price = variables["variants"][0]["price"]
            data = {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}
        elif "productVariants(" in query:
            data = {"productVariants": {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}}
        elif "productCreate" in query:
            created = {
                "id": "gid://shopify/Product/42",
                "variants": {"edges": [{"node": {"id": "gid://shopify/ProductVariant/7"}}]},
            }
            data = {"productCreate": {"product": created, "userErrors": []}}
        elif "webhookSubscriptionCreate" in query:
            created = {"webhookSubscription": {"id": "gid://shopify/WebhookSubscription/9"}, "userErrors": []}
            data = {"webhookSubscriptionCreate": created}
        elif "webhookSubscriptionDelete" in query:
            data = {"webhookSubscriptionDelete": {"deletedWebhookSubscriptionId": variables["id"], "userErrors": []}}
        elif "orders(" in query:
            line = {
                "product": {"id": "gid://shopify/Product/42"},
                "quantity": 2,
                "originalTotalSet": {"shopMoney": {"amount": "39.98"}},
            }
            # createdAt and both pageInfo objects: fetch_product_sales_data reads them since BUG-484.
            line_items = {"edges": [{"node": line}], "pageInfo": {"hasNextPage": False, "endCursor": "l"}}
            order = {
                "node": {"id": "gid://shopify/Order/1", "createdAt": "2026-11-15T10:00:00Z", "lineItems": line_items}
            }
            data = {"orders": {"edges": [order], "pageInfo": {"hasNextPage": False, "endCursor": "o"}}}
        elif "products(" in query:
            data = {
                "products": {"edges": [{"node": self._product(), "cursor": "c"}], "pageInfo": {"hasNextPage": False}}
            }
        elif "product(id:" in query:
            data = {"product": self._product()}
        elif "shop {" in query:
            data = {"shop": {"id": "gid://shopify/Shop/1", "name": "My Store"}}
        else:
            return httpx.Response(400, json={"errors": [{"message": "a query this test does not know"}]})
        return httpx.Response(200, json={"data": data})


@pytest.fixture
def ctx(network, monkeypatch):
    """The real services and HTTP client; an ordinary store and shop behind the mock, both public."""
    network.resolve(HOST)
    network.resolve(SHOP)
    WooStore(network)
    network.answer("POST", GRAPHQL_URL, Shop())
    monkeypatch.setattr(
        importlib.import_module("services.integration.shopify_pricing"), "_VERIFICATION_DELAY_SECONDS", 0
    )
    product_sync = importlib.import_module("services.integration.product_sync_service")
    monkeypatch.setattr(product_sync, "decrypt_token", {b"woo": KEYS, b"shopify": TOKEN}.__getitem__)
    item = SimpleNamespace(
        id=uuid4(),
        name="Widget",
        description="A widget",
        category="Gadgets",
        sku="W-1",
        current_price=19.99,
        is_active=True,
    )
    return SimpleNamespace(
        network=network,
        http_client=importlib.import_module("services.integration.http_client"),
        schemas=importlib.import_module("services.integration.schemas"),
        woo=importlib.import_module("services.integration.woocommerce_service").WooCommerceService(),
        shopify=importlib.import_module("services.integration.shopify_service").ShopifyService(),
        sync=product_sync.ProductSyncService(db=AsyncMock()),
        item=item,
    )


# ---------------------------------------------------------------------------
# Every operation: how it is called, what an ordinary store is sent, what comes back
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Operation:
    name: str
    host: str
    run: Callable[[SimpleNamespace], Awaitable[object]]
    requests: list  # (method, URL) an ordinary store is sent, in order
    result: object  # what the operation returns then
    refused: object  # ... when the store's host is refused (nothing sent)
    attempts: int  # requests it tries before it gives up when each one is refused or fails at once
    redirected: object  # ... when the store answers every request with a redirect
    answer_refused: object  # ... when that redirect's Location is not read


def price_request(ctx):
    return ctx.schemas.PriceUpdateRequest(external_product_id="42", new_price=25.0)


async def woo_verify_credentials(ctx):
    return await ctx.woo.verify_credentials(STORE, KEYS)


async def woo_health_check(ctx):
    return str(await ctx.woo.health_check(STORE, KEYS))


async def woo_fetch_products(ctx):
    result = await ctx.woo.fetch_products(STORE, KEYS)
    return (result.success, result.error, [product.id for product in result.products or []])


async def woo_fetch_single_product(ctx):
    found = await ctx.woo.fetch_single_product(STORE, KEYS, "42")
    return found and (found.id, found.price)


async def woo_update_price(ctx):
    response = await ctx.woo.update_price(STORE, KEYS, price_request(ctx))
    return (response.result.value, response.old_price, response.error)


async def woo_register_webhooks(ctx):
    results = await ctx.woo.register_webhooks(STORE, KEYS, WOO_CALLBACK, "the-secret")
    return [(r.success, r.webhook_id, r.error) for r in results]


async def woo_unregister_webhooks(ctx):
    return await ctx.woo.unregister_webhooks(STORE, KEYS, ["1", "2"])


async def woo_push_product(ctx):
    integration = SimpleNamespace(id=uuid4(), store_url=STORE, access_token_encrypted=b"woo")
    return await ctx.sync._push_to_woocommerce(ctx.item, integration)


async def shop_health_check(ctx):
    return str(await ctx.shopify.health_check(SHOP, TOKEN))


async def shop_verify_credentials(ctx):
    return await ctx.shopify.verify_credentials(SHOP, TOKEN)


async def shop_validate_token(ctx):
    try:
        await ctx.shopify.validate_token_or_raise(SHOP, TOKEN, integration_id="integration-1")
    except Exception as exc:
        return type(exc).__name__
    return "valid"


async def shop_fetch_products(ctx):
    result = await ctx.shopify.fetch_products(SHOP, TOKEN)
    return (result.success, result.error, [product.id for product in result.products or []])


# fetch_product_cursors raises for a page it cannot read (BUG-467); it returned [None] before.
CURSORS_NOT_LISTED = "Shopify product pages could not be listed (page 1): "


async def shop_fetch_product_cursors(ctx):
    """The cursors, or the reason and message of the ProductCursorEnumerationError raised instead."""
    error_class = importlib.import_module("services.integration.shopify_products").ProductCursorEnumerationError
    try:
        return await ctx.shopify.fetch_product_cursors(SHOP, TOKEN)
    except error_class as exc:
        return (exc.reason, str(exc))


async def shop_fetch_single_product(ctx):
    found = await ctx.shopify.fetch_single_product(SHOP, TOKEN, "42")
    return found and (found.id, found.price)


async def shop_update_price(ctx):
    response = await ctx.shopify.update_price(SHOP, TOKEN, price_request(ctx))
    return (response.result.value, response.old_price, response.error)


async def shop_register_webhooks(ctx):
    results = await ctx.shopify.register_webhooks(SHOP, TOKEN, SHOPIFY_CALLBACK)
    return [(r.success, r.webhook_id, r.error) for r in results]


async def shop_unregister_webhooks(ctx):
    return await ctx.shopify.unregister_webhooks(SHOP, TOKEN, ["1"])


# fetch_product_sales_data raises for a failure that may pass, a failure on the way among them
# (R7-A, BUG-484 follow-up); it returned None before.
SALES_UNAVAILABLE = ("unavailable", "the request to the store failed on the way")


async def shop_fetch_product_sales_data(ctx):
    """The sales, None, or ("unavailable", the reason of the SalesDataUnavailableError raised instead)."""
    error_class = importlib.import_module("services.integration.shopify_orders").SalesDataUnavailableError
    try:
        return await ctx.shopify.fetch_product_sales_data(SHOP, TOKEN, "42", "2026-11-01", "2026-11-30")
    except error_class as exc:
        return ("unavailable", exc.reason)


async def woo_fetch_product_sales_data(ctx):
    """As shop_fetch_product_sales_data."""
    error_class = importlib.import_module("services.integration.shopify_orders").SalesDataUnavailableError
    try:
        return await ctx.woo.fetch_product_sales_data(STORE, KEYS, "42", "2026-11-01", "2026-11-30")
    except error_class as exc:
        return ("unavailable", exc.reason)


async def shop_push_product(ctx):
    integration = SimpleNamespace(id=uuid4(), store_url=SHOP, access_token_encrypted=b"shopify")
    return await ctx.sync._push_to_shopify(ctx.item, integration)


PUSH_REFUSED = {"success": False, "error": NOT_ALLOWED, "error_code": "INVALID_STORE_URL"}
WOO_PUSH_FAILED = {
    "success": False,
    "error": "Could not push the product to WooCommerce",
    "error_code": "UNKNOWN_ERROR",
}
SHOP_PUSH_FAILED = {
    "success": False,
    "error": "Could not check whether the store already has an item with this SKU. "
    "Nothing was created: try again later.",
    "error_code": "STORE_CHECK_FAILED",
}

WOOCOMMERCE = [
    Operation(
        "woocommerce.verify_credentials",
        HOST,
        woo_verify_credentials,
        [("GET", f"{PRODUCTS_URL}?per_page=1")],
        True,
        False,
        1,
        False,
        False,
    ),
    Operation(
        "woocommerce.health_check",
        HOST,
        woo_health_check,
        [("GET", f"{PRODUCTS_URL}?per_page=1")],
        "healthy",
        "unhealthy",
        1,
        "unhealthy",
        "unhealthy",
    ),
    Operation(
        "woocommerce.fetch_products",
        HOST,
        woo_fetch_products,
        [("GET", f"{PRODUCTS_URL}?per_page=100&page=1")],
        (True, None, ["42"]),
        (False, NOT_ALLOWED, []),
        1,
        (False, STORE_ERROR, []),
        (False, UNREACHABLE, []),
    ),
    Operation(
        "woocommerce.fetch_single_product",
        HOST,
        woo_fetch_single_product,
        [("GET", f"{PRODUCTS_URL}/42")],
        ("42", 19.99),
        None,
        1,
        None,
        None,
    ),
    Operation(
        "woocommerce.update_price",
        HOST,
        woo_update_price,
        [("GET", f"{PRODUCTS_URL}/42"), ("PUT", f"{PRODUCTS_URL}/42"), ("GET", f"{PRODUCTS_URL}/42")],
        ("success", 19.99, None),
        ("failed", None, NOT_ALLOWED),
        1,  # the item is read first: nothing is written without it
        ("failed", None, STORE_ERROR),
        ("failed", None, UNREACHABLE),
    ),
    Operation(
        "woocommerce.register_webhooks",
        HOST,
        woo_register_webhooks,
        [("GET", WEBHOOK_LIST), *[("POST", WEBHOOKS_URL)] * 4],
        [(True, "7", None)] * 4,
        [(False, None, NOT_ALLOWED)] * 4,
        1,  # the list: nothing is created without it
        [(False, None, STORE_ERROR)] * 4,
        [(False, None, UNREACHABLE)] * 4,
    ),
    Operation(
        "woocommerce.unregister_webhooks",
        HOST,
        woo_unregister_webhooks,
        [("DELETE", f"{WEBHOOKS_URL}/1?force=true"), ("DELETE", f"{WEBHOOKS_URL}/2?force=true")],
        True,
        False,
        2,
        False,
        False,
    ),
    Operation(
        "woocommerce.product_push",
        HOST,
        woo_push_product,
        [("POST", PRODUCTS_URL)],
        {"success": True, "external_product_id": "42", "external_url": f"{STORE}/p/widget", "platform": "woocommerce"},
        PUSH_REFUSED,
        1,
        {"success": False, "error": "WooCommerce returned an error", "error_code": "API_ERROR"},
        WOO_PUSH_FAILED,
    ),
]

SHOPIFY = [
    Operation(
        "shopify.health_check",
        SHOP,
        shop_health_check,
        [("POST", GRAPHQL_URL)],
        "healthy",
        "unhealthy",
        1,
        "unhealthy",
        "unhealthy",
    ),
    Operation(
        "shopify.verify_credentials",
        SHOP,
        shop_verify_credentials,
        [("POST", GRAPHQL_URL)],
        True,
        False,
        1,
        False,
        False,
    ),
    Operation(
        "shopify.validate_token_or_raise",
        SHOP,
        shop_validate_token,
        [("POST", GRAPHQL_URL)],
        "valid",
        "StoreUrlNotAllowedError",
        1,
        "HTTPStatusError",
        "StoreAnswerRefusedError",
    ),
    Operation(
        "shopify.fetch_products",
        SHOP,
        shop_fetch_products,
        [("POST", GRAPHQL_URL)],
        (True, None, ["42"]),
        (False, REFUSED, []),
        1,
        (False, "HTTP 302", []),
        (False, ANSWER_REFUSED, []),
    ),
    Operation(
        "shopify.fetch_product_cursors",
        SHOP,
        shop_fetch_product_cursors,
        [("POST", GRAPHQL_URL)],
        [None],
        ("request_failed", CURSORS_NOT_LISTED + REFUSED),
        1,
        ("http_error", CURSORS_NOT_LISTED + "Shopify answered HTTP 302"),
        ("connection_error", CURSORS_NOT_LISTED + "the request to Shopify failed (StoreAnswerRefusedError)"),
    ),
    Operation(
        "shopify.fetch_single_product",
        SHOP,
        shop_fetch_single_product,
        [("POST", GRAPHQL_URL)],
        ("42", 19.99),
        None,
        1,
        None,
        None,
    ),
    Operation(
        "shopify.update_price",
        SHOP,
        shop_update_price,
        [("POST", GRAPHQL_URL)] * 3,
        ("success", 19.99, None),
        ("failed", None, REFUSED),
        1,
        ("failed", None, "HTTP 302"),
        ("failed", None, UNREACHABLE),
    ),
    Operation(
        "shopify.register_webhooks",
        SHOP,
        shop_register_webhooks,
        [("POST", GRAPHQL_URL)] * 5,
        [(True, "9", None)] * 5,
        [(False, None, REFUSED)] * 5,
        5,
        [(False, None, SHOPIFY_HTTP_ERROR)] * 5,  # it was str() of httpx's HTTPStatusError
        [(False, None, ANSWER_REFUSED)] * 5,
    ),
    Operation(
        "shopify.unregister_webhooks",
        SHOP,
        shop_unregister_webhooks,
        [("POST", GRAPHQL_URL)],
        True,
        False,
        1,
        False,
        False,
    ),
    Operation(
        "woocommerce.fetch_product_sales_data",
        HOST,
        woo_fetch_product_sales_data,
        [("GET", ORDERS_PAGE)],
        {"revenue": Decimal("39.98"), "units": 2, "currency": "USD"},
        SALES_UNAVAILABLE,  # a name that cannot be looked up is refused too, and may be found later
        1,
        None,
        SALES_UNAVAILABLE,
    ),
    Operation(
        "shopify.fetch_product_sales_data",
        SHOP,
        shop_fetch_product_sales_data,
        [("POST", GRAPHQL_URL)],
        {"revenue": Decimal("39.98"), "units": 2},
        None,
        1,
        None,
        SALES_UNAVAILABLE,  # StoreAnswerRefusedError, an httpx.RequestError, as fetch_product_cursors reads it
    ),
    Operation(
        "shopify.product_push",
        SHOP,
        shop_push_product,
        # The search for the SKU (BUG-667), productCreate, then productVariantsBulkUpdate for the
        # default variant's price and SKU (BUG-469)
        [("POST", GRAPHQL_URL)] * 3,
        {"success": True, "external_product_id": "42", "external_variant_id": "7", "platform": "shopify"},
        SHOP_PUSH_FAILED,
        1,
        SHOP_PUSH_FAILED,
        SHOP_PUSH_FAILED,
    ),
]

OPERATIONS = WOOCOMMERCE + SHOPIFY


def every(operations):
    return pytest.mark.parametrize("op", operations, ids=[op.name for op in operations])


def answer_every_request(ctx, op, response: httpx.Response) -> None:
    for method, url in set(op.requests):
        ctx.network.answer(method, url, response)


# ---------------------------------------------------------------------------
# An ordinary store: the same requests and results, each sent to the address checked
# ---------------------------------------------------------------------------


class TestAnOrdinaryStore:
    @every(OPERATIONS)
    async def test_same_requests_and_results_each_sent_to_the_address_its_lookup_checked(self, ctx, op):
        assert await op.run(ctx) == op.result
        assert ctx.network.sent == op.requests
        assert ctx.network.lookups == [op.host] * len(op.requests)  # one per request, the transport's
        assert ctx.network.connections == [pinned(op.host)] * len(op.requests)

    @pytest.mark.parametrize(
        ("store_url", "host_header"),
        [
            ("https://shop.example:8443/wordpress", "shop.example:8443"),
            ("http://shop.example", "shop.example"),
            ("shop.example", "shop.example"),
        ],
    )
    async def test_port_plain_http_and_sub_directory_keep_the_name_in_host_and_sni(self, ctx, store_url, host_header):
        base = store_url if "://" in store_url else f"https://{store_url}"
        ctx.network.answer("GET", f"{base}/wp-json/wc/v3/products?per_page=1", httpx.Response(200, json=[]))

        assert str(await ctx.woo.health_check(store_url, KEYS)) == "healthy"
        assert ctx.network.connections == [Connection(PUBLIC_IP, host_header, HOST, pinned=True)]


# ---------------------------------------------------------------------------
# DNS rebinding: public for the first lookup, 127.0.0.1 for every later one
# ---------------------------------------------------------------------------


class TestAResolverThatChangesItsAnswer:
    """
    The first lookup of the host answers a public address and every later one 127.0.0.1.
    A check that looked the host up on its own and a connection that looked it up again
    sent the request to 127.0.0.1. Now the lookup the check judges is the one the
    connection uses: the first request goes to the public address, and any request whose
    lookup answers 127.0.0.1 is refused.
    """

    @every(OPERATIONS)
    async def test_no_request_reaches_the_address_a_later_lookup_answers(self, ctx, op):
        ctx.network.resolve_in_turn(op.host, [PUBLIC_IP], [LOOPBACK])
        ctx.network.unpinned_clients_resolve = True  # a client that is not pinned would show where it connects

        await op.run(ctx)

        assert LOOPBACK not in [connection.address for connection in ctx.network.connections]
        assert ctx.network.connections == [pinned(op.host)]

    @every([op for op in OPERATIONS if len(op.requests) == 1])
    async def test_a_single_request_gets_the_ordinary_answer_from_the_public_address(self, ctx, op):
        ctx.network.resolve_in_turn(op.host, [PUBLIC_IP], [LOOPBACK])

        assert await op.run(ctx) == op.result
        assert ctx.network.connections == [pinned(op.host)]


# ---------------------------------------------------------------------------
# Hosts that are refused: nothing is sent, and nothing is retried as a network error
# ---------------------------------------------------------------------------


class TestRefusedHosts:
    @every(OPERATIONS)
    async def test_one_address_that_is_not_public_among_public_ones_is_refused(self, ctx, op):
        ctx.network.resolve_in_turn(op.host, [PUBLIC_IP, INTERNAL, OTHER_PUBLIC_IP])

        assert await op.run(ctx) == op.refused
        assert ctx.network.connections == []
        assert ctx.network.lookups == [op.host] * op.attempts  # one per request tried: no retry

    @every([op for op in OPERATIONS if op.host == HOST])
    async def test_a_woocommerce_store_that_does_not_resolve_is_refused(self, ctx, op):
        ctx.network.resolve_in_turn(HOST, socket.gaierror(socket.EAI_NONAME, "no such name"))

        assert await op.run(ctx) == op.refused
        assert ctx.network.connections == []
        assert ctx.network.lookups == [HOST] * op.attempts

    @pytest.mark.parametrize(
        ("run", "result", "attempts"),
        [
            pytest.param(shop_health_check, "unhealthy", 2, id="health_check"),
            pytest.param(shop_validate_token, "ShopLookupFailedError", 2, id="validate_token_or_raise"),
            pytest.param(
                shop_fetch_products,
                (False, "The shop's host name could not be resolved", []),
                4,
                id="fetch_products",
            ),
        ],
    )
    async def test_a_shop_host_that_does_not_resolve_is_a_connection_error_retried_as_before(
        self, ctx, run, result, attempts
    ):
        """Shopify's DNS answers for every shop: a failed lookup is a failure on the way, as when httpx looked up."""
        ctx.network.resolve_in_turn(SHOP, socket.gaierror(socket.EAI_AGAIN, "temporary failure"))

        assert await run(ctx) == result
        assert ctx.network.connections == []
        assert ctx.network.lookups == [SHOP] * attempts  # 1 + the call's max_retries

    async def test_the_shop_lookup_error_is_the_connection_error_callers_know(self, ctx):
        """validate_token_or_raise documents httpx.RequestError for a network failure: so it stays."""
        ctx.network.resolve_in_turn(SHOP, socket.gaierror(socket.EAI_AGAIN, "temporary failure"))

        with pytest.raises(httpx.ConnectError):
            await ctx.shopify.validate_token_or_raise(SHOP, TOKEN, integration_id="integration-1")


# ---------------------------------------------------------------------------
# Redirects: never followed; a Location that is not read is a failure, not retried
# ---------------------------------------------------------------------------


class TestRedirects:
    @pytest.mark.parametrize(
        "location",
        ["http://127.0.0.1:8080/wp-json/wc/v3/products", "http://169.254.169.254/latest/meta-data/", "/elsewhere"],
    )
    @every(OPERATIONS)
    async def test_a_redirect_is_not_followed(self, ctx, op, location):
        answer_every_request(ctx, op, redirect(location))

        assert await op.run(ctx) == op.redirected
        assert ctx.network.connections == [pinned(op.host)] * op.attempts  # the store's own address only

    # "http:127.0.0.1/": a scheme and no host, which httpx completes with the store's host
    # and then cannot make a URL of (core.safe_fetch refuses it since 2026-12-01; before,
    # httpx raised a bare InvalidURL).
    @pytest.mark.parametrize("location", [UNREADABLE_LOCATION, "http:127.0.0.1/"], ids=["long-host", "no-host"])
    @every(OPERATIONS)
    async def test_a_redirect_whose_location_is_not_read_fails_once_and_is_not_retried(self, ctx, op, location):
        answer_every_request(ctx, op, redirect(location))

        assert await op.run(ctx) == op.answer_refused
        assert ctx.network.connections == [pinned(op.host)] * op.attempts  # each request sent once


# ---------------------------------------------------------------------------
# Logs: what a refusal or a refused answer logs never carries the merchant's credentials
# ---------------------------------------------------------------------------

CREDENTIALS = ["ck_0123456789", "cs_0123456789", base64.b64encode(KEYS.encode()).decode(), TOKEN]


class TestLogs:
    @pytest.mark.parametrize("scenario", ["internal address", "no address", "refused redirect"])
    @every(OPERATIONS)
    async def test_no_log_line_carries_the_merchants_credentials(self, ctx, op, scenario, caplog):
        caplog.set_level(logging.DEBUG)
        if scenario == "internal address":
            ctx.network.resolve_in_turn(op.host, [PUBLIC_IP, INTERNAL])
        elif scenario == "no address":
            ctx.network.resolve_in_turn(op.host, socket.gaierror(socket.EAI_NONAME, "no such name"))
        else:
            answer_every_request(ctx, op, redirect(UNREADABLE_LOCATION))

        await op.run(ctx)

        logged = "\n".join(f"{record.getMessage()} {record.exc_text or ''}" for record in caplog.records)
        assert "request" in logged  # the refusal was logged
        for credential in CREDENTIALS:
            assert credential not in logged


# ---------------------------------------------------------------------------
# The store's circuit breaker
# ---------------------------------------------------------------------------


class TestTheCircuitBreaker:
    @pytest.mark.parametrize(
        ("store_url", "platform", "host", "url"),
        [(STORE, "woocommerce", HOST, PRODUCTS_URL), (SHOP, "shopify", SHOP, GRAPHQL_URL)],
        ids=["woocommerce", "shopify"],
    )
    async def test_requests_refused_for_their_address_do_not_open_it(self, ctx, store_url, platform, host, url):
        """
        Five failures open a store's breaker. A refused address says nothing about the
        store: the check before every request used to refuse it before the breaker, and
        the transport's refusal does not count either.
        """
        ctx.network.resolve(host, INTERNAL)

        async with ctx.http_client.RetryableClient(store_url, platform) as client:
            for _ in range(6):
                with pytest.raises(ctx.http_client.StoreUrlNotAllowedError):
                    await client.post(url, json={})
            ctx.network.resolve(host)
            response = await client.post(url, json={"query": "{ shop { id } }"})

        assert response.status_code in (200, 201)
        assert ctx.network.connections == [pinned(host)]

    async def test_answers_refused_unread_count_as_failures_of_the_store(self, ctx):
        """Like any answer that breaks the protocol: five open the breaker, and the next call is not sent."""
        circuit_breaker = importlib.import_module("services.integration.circuit_breaker")
        ctx.network.answer("GET", PRODUCTS_URL, redirect(UNREADABLE_LOCATION))

        async with ctx.http_client.RetryableClient(STORE, "woocommerce") as client:
            for _ in range(5):
                with pytest.raises(ctx.http_client.StoreAnswerRefusedError):
                    await client.get(PRODUCTS_URL)
            with pytest.raises(circuit_breaker.CircuitOpenError):
                await client.get(PRODUCTS_URL)

        assert ctx.network.connections == [pinned(HOST)] * 5


# ---------------------------------------------------------------------------
# Cookies and lookup threads
# ---------------------------------------------------------------------------


class TestCookies:
    @pytest.mark.parametrize(
        ("answers", "run", "topics"),
        [
            pytest.param(
                {
                    ("GET", WEBHOOK_LIST): lambda _request: httpx.Response(200, json=[]),
                    ("POST", WEBHOOKS_URL): lambda _request: httpx.Response(201, json={"id": 7}),
                },
                woo_register_webhooks,
                4,
                id="woocommerce",
            ),
            pytest.param({("POST", GRAPHQL_URL): Shop()}, shop_register_webhooks, 5, id="shopify"),
        ],
    )
    async def test_a_cookie_the_store_sets_is_not_sent_back(self, ctx, answers, run, topics):
        """The webhook registrations send several requests through one client: none carries the store's cookie."""

        def with_a_cookie(request):
            answer = answers[(request.method, str(request.url))](request)
            return httpx.Response(
                answer.status_code,
                headers=[(b"Set-Cookie", b"store_session=s3cr3t; Path=/"), (b"Content-Type", b"application/json")],
                content=answer.content,
            )

        for method, url in answers:
            ctx.network.answer(method, url, with_a_cookie)

        results = await run(ctx)

        assert [success for success, _webhook_id, _error in results] == [True] * topics
        assert len(ctx.network.requests) >= topics
        assert {request.headers.get("cookie") for request in ctx.network.requests} == {None}


class TestLookupThreads:
    @pytest.fixture
    def threads(self, ctx, monkeypatch):
        names = []

        def lookup(host, *args, **kwargs):
            names.append(threading.current_thread().name)
            return ctx.network.getaddrinfo(host, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", lookup)
        return names

    @pytest.mark.parametrize(
        ("run", "pool"),
        [
            (woo_health_check, "store-api-dns"),
            (woo_push_product, "store-api-dns"),
            (shop_health_check, "shopify-api-dns"),
        ],
        ids=["woocommerce", "woocommerce-push", "shopify"],
    )
    async def test_each_platform_looks_its_hosts_up_on_threads_of_its_own(self, ctx, threads, run, pool):
        await run(ctx)

        assert threads
        assert all(name.startswith(pool) for name in threads)

    async def test_a_store_url_about_to_be_saved_is_checked_on_the_same_threads(self, ctx, threads):
        assert await ctx.http_client.store_url_problem(STORE) is None
        assert threads
        assert all(name.startswith("store-api-dns") for name in threads)

    async def test_lookups_a_woocommerce_host_holds_up_do_not_hold_up_shopify_requests(self, ctx, monkeypatch):
        """
        A lookup that does not come back holds its thread until the system resolver gives up,
        and a merchant chooses a WooCommerce store's DNS server. With every WooCommerce lookup
        thread held, a Shopify request still gets its lookup.
        """
        ctx.network.resolve("stuck.example")
        release = threading.Event()

        def lookup(host, *args, **kwargs):
            if host == "stuck.example":
                release.wait(timeout=30)
            return ctx.network.getaddrinfo(host, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", lookup)
        try:
            monkeypatch.setattr(ctx.http_client, "DNS_CHECK_TIMEOUT_SECONDS", 0.2)
            held = await asyncio.gather(*(ctx.woo.health_check("https://stuck.example", KEYS) for _ in range(4)))
            assert [str(status) for status in held] == ["unhealthy"] * 4  # each lookup given up, its thread still held

            # Ample time for a lookup that gets a thread; none comes free before `release`.
            monkeypatch.setattr(ctx.http_client, "DNS_CHECK_TIMEOUT_SECONDS", 5.0)
            assert str(await ctx.shopify.health_check(SHOP, TOKEN)) == "healthy"
        finally:
            release.set()


# ---------------------------------------------------------------------------
# A store URL about to be saved
# ---------------------------------------------------------------------------


class TestAStoreUrlAboutToBeSaved:
    async def test_a_name_with_one_address_that_is_not_public_is_refused(self, ctx):
        ctx.network.resolve_in_turn(HOST, [PUBLIC_IP, INTERNAL])

        assert await ctx.http_client.store_url_problem(STORE) == "not a public address"
        with pytest.raises(ctx.http_client.StoreUrlNotAllowedError):
            await ctx.http_client.ensure_request_allowed("woocommerce", STORE)
        assert ctx.network.connections == []

    async def test_a_name_that_does_not_resolve_is_refused(self, ctx):
        assert await ctx.http_client.store_url_problem("https://gone.example") == "could not be checked"
        with pytest.raises(ctx.http_client.StoreUrlNotAllowedError):
            await ctx.http_client.ensure_request_allowed("woocommerce", "https://gone.example")
