"""
WooCommerceService.fetch_product_sales_data: a product's sales in the orders of a WooCommerce store
(BUG-933, 2026-12-24). Every order of the range, or None, or SalesDataUnavailableError; never the
total of part of the range.

The real service and RetryableClient; the store (WooOrders) is a stand-in behind the `network`
fixture. It reads "after", "before", "product" and the offset from the request, as WooCommerce does.
"""

import importlib
import logging
from datetime import datetime, timedelta
from decimal import Decimal

import httpx
import pytest

HOST = "woo.example.com"
STORE = f"https://{HOST}"
KEYS = "ck_0123456789:cs_0123456789"
LOGGER = "services.integration.woocommerce_orders"
START, END = "2026-11-01T00:00:00+00:00", "2026-11-07T23:59:59+00:00"


def item(product: int = 42, quantity: int = 1, subtotal: str = "10.00", **more) -> dict:
    return {"product_id": product, "variation_id": 0, "quantity": quantity, "subtotal": subtotal, **more}


def order(number: int, *items: dict, created: str = "2026-11-03T10:00:00", status: str = "completed", **more) -> dict:
    return {
        "id": number,
        "status": status,
        "date_created_gmt": created,
        "date_paid_gmt": None,
        "currency": "EUR",
        "line_items": list(items) or [item()],
        **more,
    }


class WooOrders:
    """
    GET /wp-json/wc/v3/orders. `utc_offset`: the hours the store's own time zone is ahead of UTC,
    for a store that does not know dates_are_gmt. `counts`: whether it sends the X-WP-* headers.
    `answers`: page -> what to send or raise instead, or to call after it; each page begins with the
    last order of the one before.
    """

    def __init__(self, orders: list, *, utc_offset: int = 0, counts: bool = True, answers: dict | None = None):
        self.orders = orders
        self.utc_offset = timedelta(hours=utc_offset)
        self.counts = counts
        self.answers = answers or {}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        query = request.url.params
        offset, size = int(query["offset"]), int(query["per_page"])
        answer = self.answers.get(offset // (size - 1) + 1)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        after, before = (datetime.fromisoformat(query[name]) for name in ("after", "before"))
        found = [
            one
            for one in self.orders
            if after < datetime.fromisoformat(one["date_created_gmt"]) + self.utc_offset < before
            and any(line["product_id"] == int(query["product"]) for line in one["line_items"])
        ]
        found.sort(key=lambda one: one["id"])
        headers = {"X-WP-Total": str(len(found)), "X-WP-TotalPages": str(-(-len(found) // size))}
        rows = found[offset : offset + size]
        if callable(answer):
            answer(self)
        return httpx.Response(200, json=rows, headers=headers if self.counts else {})


@pytest.fixture
def woo(network, monkeypatch):
    """woo(orders, ...): puts a WooOrders behind the store's orders address, whatever the query."""
    network.resolve(HOST)

    def install(orders: list, **options) -> WooOrders:
        store = WooOrders(orders, **options)

        class AnyQuery(dict):
            def get(self, key, default=None):
                method, url = key
                at_the_orders = method == "GET" and url.startswith(f"{STORE}/wp-json/wc/v3/orders?")
                return store if at_the_orders else super().get(key, default)

        monkeypatch.setattr(network, "_answers", AnyQuery())
        return store

    return install


@pytest.fixture
def svc(network):
    return importlib.import_module("services.integration.woocommerce_service").WooCommerceService()


@pytest.fixture
def unavailable():
    return importlib.import_module("services.integration.shopify_orders").SalesDataUnavailableError


async def sales(svc, *, product: str = "42", start: str = START, end: str = END, keys: str = KEYS):
    return await svc.fetch_product_sales_data(
        store_url=STORE, access_token=keys, external_product_id=product, created_at_min=start, created_at_max=end
    )


# ---------------------------------------------------------------------------
# What counts
# ---------------------------------------------------------------------------


async def test_the_products_line_items_of_the_range_are_added_up(svc, woo):
    """Its variations too, before discounts (subtotal, not total) and without taxes; not other products'."""
    store = woo(
        [
            order(1, item(42, 2, "20.00", total="15.00", subtotal_tax="4.00"), item(9, 1, "99.00")),
            order(2, item(42, 1, "10.10", variation_id=421), item(42, 3, "33.00", variation_id=422)),
            order(3, item(9, 5, "50.00")),
        ]
    )

    assert await sales(svc) == {"revenue": Decimal("63.10"), "units": 6, "currency": "EUR"}
    [request] = store.requests
    assert request.headers["authorization"].startswith("Basic ")
    assert "ck_" not in str(request.url)
    assert "billing" not in request.url.params["_fields"]


async def test_a_range_without_orders_is_no_sales(svc, woo):
    woo([])
    assert await sales(svc) == {"revenue": Decimal("0"), "units": 0, "currency": None}


@pytest.mark.parametrize(
    ("status", "paid", "counts"),
    [
        ("processing", None, True),  # cash on delivery is paid at the end
        ("on-hold", None, True),
        ("completed", "2026-11-03T10:01:00", True),
        ("refunded", "2026-11-03T10:01:00", True),
        ("cancelled", "2026-11-03T10:01:00", True),
        ("shipped", "2026-11-03T10:01:00", True),  # a plugin's status
        ("cancelled", None, False),  # a checkout the customer left
        ("pending", None, False),
        ("failed", None, False),
        ("checkout-draft", None, False),
    ],
)
async def test_which_orders_are_sales(svc, woo, status, paid, counts):
    woo([order(1, item(42, 3, "30.00"), status=status, date_paid_gmt=paid)])
    assert (await sales(svc))["units"] == (3 if counts else 0)


async def test_an_unpaid_order_with_a_plugins_status_gives_no_total(svc, woo):
    """Cash on delivery that is "shipped", or a quote: nobody here can tell."""
    woo([order(1), order(2, status="shipped")])
    assert await sales(svc) is None


@pytest.mark.parametrize("utc_offset", [0, 14, -12, 1])
async def test_the_range_is_utc_whatever_the_stores_time_zone_is(svc, woo, utc_offset):
    """A store whose WooCommerce does not know dates_are_gmt reads the range in its own time zone."""
    store = woo(
        [
            order(1, item(42, 1), created="2026-10-31T23:59:59"),
            order(2, item(42, 10), created="2026-11-01T00:00:00"),
            order(3, item(42, 100), created="2026-11-07T23:59:59"),
            order(4, item(42, 1000), created="2026-11-08T00:00:00"),
        ],
        utc_offset=utc_offset,
    )

    assert (await sales(svc))["units"] == 110
    query = store.requests[0].url.params
    assert query["dates_are_gmt"] == "true"
    # Without an offset: WordPress turns a time that has one into the store's own time zone.
    assert not query["after"].endswith(("Z", "+00:00"))


# ---------------------------------------------------------------------------
# Every page, or no total
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("counts", [True, False])
@pytest.mark.parametrize("orders", [100, 101, 250])
async def test_every_page_is_read(svc, woo, orders, counts):
    """Some hosts strip the X-WP-* headers: then the pages are read until one has nothing new."""
    store = woo([order(number) for number in range(1, orders + 1)], counts=counts)

    assert await sales(svc) == {"revenue": Decimal("10.00") * orders, "units": orders, "currency": "EUR"}
    pages = -(-orders // 100)
    assert len(store.requests) == (pages if counts else pages + 1)


async def test_more_pages_than_the_bound_give_no_total(svc, woo, monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=LOGGER)
    monkeypatch.setattr(importlib.import_module(LOGGER), "MAX_ORDER_PAGES", 2)
    store = woo([order(number) for number in range(1, 202)])

    assert await sales(svc) is None
    assert len(store.requests) == 2
    assert "more than 2 pages" in caplog.text


@pytest.mark.parametrize("counts", [True, False])
@pytest.mark.parametrize("added", [[], [order(900)]])
async def test_an_order_removed_while_the_pages_are_read_gives_no_short_total(svc, woo, unavailable, counts, added):
    """The order after the first page moves onto it, and no later page has it. The count does not show
    it when another order comes in at the same time, or when the host strips it."""

    def change(store):
        store.orders[:] = store.orders[1:] + added

    store = woo([order(number) for number in range(1, 151)], counts=counts, answers={1: change})

    with pytest.raises(unavailable) as raised:
        await sales(svc)
    assert raised.value.reason == unavailable.STORE_ERROR
    assert len(store.requests) == 2


async def test_an_answer_that_lacks_orders_it_counts_gives_no_total(svc, woo, unavailable):
    """WooCommerce leaves out an order the keys may not read, and counts it."""
    woo([], answers={1: httpx.Response(200, json=[order(1)], headers={"X-WP-Total": "2"})})
    with pytest.raises(unavailable):
        await sales(svc)


async def test_an_order_added_while_the_pages_are_read_changes_nothing(svc, woo):
    woo(
        [order(number) for number in range(1, 151)],
        answers={1: lambda store: store.orders.append(order(900, created="2026-11-08T05:00:00"))},
    )
    assert (await sales(svc))["units"] == 150


@pytest.mark.parametrize(
    "answer",
    [
        {"code": "rest_no_route"},
        ["order"],
        [{**order(1), "id": None}],
        [{**order(1), "date_created_gmt": None}],
        [{**order(1), "status": None}],
        [{**order(1), "line_items": None}],
        [order(1, {"quantity": 1, "subtotal": "10.00"})],
        [order(1, item(quantity=None))],
        [order(1, item(subtotal=None))],
        [order(1, item(subtotal="NaN"))],
        [order(1), order(2, currency="USD")],
    ],
)
async def test_an_answer_that_cannot_be_read_gives_no_total(svc, woo, answer):
    woo([], answers={1: httpx.Response(200, json=answer, headers={"X-WP-Total": "1"})})
    assert await sales(svc) is None


async def test_an_answer_that_is_not_json_gives_no_total(svc, woo):
    woo([], answers={1: httpx.Response(200, text="<html>jane@example.com</html>")})
    assert await sales(svc) is None


@pytest.mark.parametrize(
    "request_of",
    [{"product": "42&status=trash"}, {"product": ""}, {"start": "soon"}, {"start": END, "end": START}],
)
async def test_a_request_that_makes_no_sense_is_not_sent(svc, woo, request_of):
    store = woo([order(1)])
    assert await sales(svc, **request_of) is None
    assert store.requests == []


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "reason", "requests"),
    [
        (httpx.Response(500), "STORE_ERROR", 2),
        (httpx.Response(503), "STORE_ERROR", 2),
        (httpx.Response(408), "STORE_ERROR", 2),
        (httpx.Response(429), "RATE_LIMITED", 2),
        (httpx.Response(401), "CREDENTIALS_REFUSED", 1),
        (httpx.Response(403), "CREDENTIALS_REFUSED", 1),
        (httpx.ConnectError("refused by woo.example.com"), "CONNECTION_FAILED", 2),
        (httpx.ReadTimeout("jane@example.com"), "CONNECTION_FAILED", 2),
    ],
)
@pytest.mark.parametrize("page", [1, 2])
async def test_a_failure_that_may_pass_raises(svc, woo, unavailable, caplog, answer, reason, requests, page):
    """On the second page too: the first one's sum is not the range's."""
    caplog.set_level(logging.WARNING, logger=LOGGER)
    store = woo([order(number) for number in range(1, 151)], answers={page: answer})

    with pytest.raises(unavailable) as raised:
        await sales(svc)

    assert raised.value.reason == getattr(unavailable, reason)
    assert (raised.value.__cause__, raised.value.__context__) == (None, None)
    assert len(store.requests) == requests + page - 1
    text = "\n".join(record.getMessage() for record in caplog.records if record.name == LOGGER)
    assert "product 42" in text
    for left_out in ("ck_", "cs_", HOST, "jane@example.com"):
        assert left_out not in text


@pytest.mark.parametrize("status", [302, 400, 404])
async def test_a_failure_that_stays_gives_no_total(svc, woo, status):
    store = woo([order(1)], answers={1: httpx.Response(status)})
    assert await sales(svc) is None
    assert len(store.requests) == 1


async def test_keys_that_cannot_be_read_may_be_replaced(svc, woo, unavailable):
    store = woo([order(1)])
    with pytest.raises(unavailable) as raised:
        await sales(svc, keys="not-a-pair")
    assert raised.value.reason == unavailable.TOKEN_UNUSABLE
    assert raised.value.__context__ is None
    assert store.requests == []


async def test_a_fetch_ends_within_its_time(svc, woo, unavailable, monkeypatch):
    """The fetches of both platforms share the bound (_SalesRequests): a slow answer, then no time left."""
    shopify_orders = importlib.import_module("services.integration.shopify_orders")
    module = importlib.import_module(LOGGER)
    now = [1000.0]

    def slow(store):
        now[0] += 60

    for one in (shopify_orders, module):
        monkeypatch.setattr(one, "monotonic", lambda: now[0])
    store = woo([order(number) for number in range(1, 151)], answers={1: slow})

    with pytest.raises(unavailable) as raised:
        await sales(svc)
    assert raised.value.reason == unavailable.OUT_OF_TIME
    assert len(store.requests) == 1
