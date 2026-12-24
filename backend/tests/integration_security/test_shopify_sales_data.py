"""
ShopifyService.fetch_product_sales_data: the sales of every order of the range, or None (BUG-484).

It read 20 pages of 50 orders at the most and returned what it had summed as the total of
the range; it read the first 100 line items of each order and no more; and an answer
without an orders list (data.get("orders", {})) read as a range without sales. The outcome
measurement (workers/tasks/outcome_measurement_tasks.py) stored those totals as the
product's sales before and after a price change.

Now it reads every page of the orders created in the range (250 a page, oldest first) and
every line item of each order (an order with more than 100 is read on with order(id:)
{ lineItems(after:) }), or returns None with a warning that says why: a request that
failed for good, an answer it cannot read, more than MAX_ORDER_PAGES pages of orders or
MAX_LINE_ITEM_PAGES further pages of line items. Never the total of part of the range. The
range is parsed, and the search query written from what was parsed (UTC, whole seconds): no
text of the caller's reaches Shopify's search syntax.

A failure that may pass (a 5xx, THROTTLED, a connection that failed, the store's circuit
breaker open, MAX_SALES_FETCH_SECONDS spent after a delayed request) raises
SalesDataUnavailableError since R7-A (BUG-484 follow-up), and so does an HTTP 401 since R8-H
(the store refused the app's credentials: its token expires and is refreshed since BUG-496);
a range one fetch cannot read in that time without a delay gives None:
test_shopify_sales_data_unavailable.py.

The real service and RetryableClient (conftest.py imports the application from disk); the
shop is a stand-in behind the `network` fixture that answers by query and variables.
"""

import importlib
import json
import logging
from decimal import Decimal

import httpx
import pytest

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN = "shpat_the_merchants_access_token"
LOGGER = "services.integration.shopify_orders"

START, END = "2026-11-01T00:00:00Z", "2026-11-30T23:59:59Z"
SEARCH = "created_at:>='2026-11-01T00:00:00Z' AND created_at:<='2026-11-30T23:59:59Z'"


def item(product: int | None = 42, quantity: int = 1, amount: str = "10.00") -> dict:
    """A line item as the queries read it (fragment SalesLineItem)."""
    return {
        "quantity": quantity,
        "product": None if product is None else {"id": f"gid://shopify/Product/{product}"},
        "originalTotalSet": {"shopMoney": {"amount": amount}},
    }


def connection(nodes: list, end_cursor: str | None = None) -> dict:
    """A connection: its nodes, and the cursor of its next page (None: the last page)."""
    return {
        "edges": [{"node": node} for node in nodes],
        "pageInfo": {"hasNextPage": end_cursor is not None, "endCursor": end_cursor},
    }


def order(number: int, *items: dict, created_at: str = "2026-11-15T10:00:00Z", more_after: str | None = None) -> dict:
    """An order with its first line items; more_after: the cursor of its further line items."""
    return {
        "id": f"gid://shopify/Order/{number}",
        "createdAt": created_at,
        "lineItems": connection(list(items), more_after),
    }


def orders_page(*orders: dict, next_after: str | None = None) -> dict:
    """The data of an answer to the orders query."""
    return {"orders": connection(list(orders), next_after)}


def further_items(*items: dict, next_after: str | None = None) -> dict:
    """The data of an answer to the query for an order's further line items."""
    return {"order": {"lineItems": connection(list(items), next_after)}}


class SalesShop:
    """
    The shop's Admin GraphQL API. `pages` maps the cursor an orders query starts after (None
    for the first page) to its answer; `further` maps (order id, cursor) to the answer for that
    order's further line items. An answer is the data of the answer, or an httpx.Response to
    send as it is. Every request is recorded: ("orders" or "order", its variables).
    """

    def __init__(self, pages: dict, further: dict | None = None):
        self.pages = pages
        self.further = further or {}
        self.requests: list[tuple[str, dict]] = []
        self.queries: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        query, variables = body["query"], body.get("variables") or {}
        self.queries.append(query)
        if "orders(" in query:
            self.requests.append(("orders", variables))
            answer = self.pages[variables.get("after")]
        elif "order(id:" in query:
            self.requests.append(("order", variables))
            answer = self.further[(variables["id"], variables.get("after"))]
        else:
            raise AssertionError(f"a query this test does not know: {query}")
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json={"data": answer})

    @property
    def afters(self) -> list:
        return [variables.get("after") for kind, variables in self.requests if kind == "orders"]


@pytest.fixture
def svc(network):
    return importlib.import_module("services.integration.shopify_service").ShopifyService()


@pytest.fixture
def orders_module():
    return importlib.import_module("services.integration.shopify_orders")


@pytest.fixture
def shop(network):
    """shop(pages, further): puts a SalesShop behind the shop's GraphQL URL."""

    def install(pages: dict, further: dict | None = None) -> SalesShop:
        fake = SalesShop(pages, further)
        network.answer("POST", GRAPHQL_URL, fake)
        return fake

    return install


async def sales(svc, start: str = START, end: str = END, product: str = "42"):
    return await svc.fetch_product_sales_data(SHOP, TOKEN, product, start, end)


def logged(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == LOGGER]


def one_order_pages(count: int) -> dict:
    """`count` pages of one order each (one unit of the product, 1.00), chained by cursors o1, o2, ..."""
    afters = [None] + [f"o{n}" for n in range(1, count)]
    return {
        after: orders_page(order(number, item(42, 1, "1.00")), next_after=f"o{number}" if number < count else None)
        for number, after in enumerate(afters, 1)
    }


# ---------------------------------------------------------------------------
# Every order of the range
# ---------------------------------------------------------------------------


class TestEveryOrderOfTheRange:
    async def test_the_product_s_line_items_are_summed(self, svc, shop):
        fake = shop(
            {
                None: orders_page(
                    order(1, item(42, 2, "39.98"), item(7, 5, "50.00")),
                    order(2, item(42, 1, "19.99"), item(None, 1, "5.00")),
                )
            }
        )

        result = await sales(svc)

        assert result == {"revenue": Decimal("59.97"), "units": 3}
        assert isinstance(result["revenue"], Decimal) and isinstance(result["units"], int)
        assert fake.requests == [("orders", {"query": SEARCH})]
        assert "orders(first: 250, sortKey: CREATED_AT, query: $query, after: $after)" in " ".join(
            fake.queries[0].split()
        )

    async def test_every_page_is_read(self, svc, shop):
        fake = shop(one_order_pages(3))

        assert await sales(svc) == {"revenue": Decimal("3.00"), "units": 3}
        assert fake.afters == [None, "o1", "o2"]
        assert [variables["query"] for _, variables in fake.requests] == [SEARCH] * 3

    async def test_more_than_twenty_pages_are_read(self, svc, shop):
        """It stopped after 20 pages and returned their total as the range's (1,000 orders of 50 a page)."""
        fake = shop(one_order_pages(25))

        assert await sales(svc) == {"revenue": Decimal("25.00"), "units": 25}
        assert len(fake.requests) == 25

    async def test_a_range_without_orders_is_zero_sales(self, svc, shop):
        shop({None: orders_page()})

        assert await sales(svc) == {"revenue": Decimal("0"), "units": 0}

    async def test_amounts_are_added_as_decimals(self, svc, shop):
        """Three line items of 0.10 are 0.30, not 0.30000000000000004."""
        shop({None: orders_page(order(1, item(42, 1, "0.10"), item(42, 1, "0.10"), item(42, 1, "0.10")))})

        assert (await sales(svc))["revenue"] == Decimal("0.30")

    async def test_nothing_is_logged(self, svc, shop, caplog):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        shop(one_order_pages(2))

        await sales(svc)

        assert logged(caplog) == []


# ---------------------------------------------------------------------------
# Every line item of each order
# ---------------------------------------------------------------------------


class TestEveryLineItem:
    async def test_an_order_with_more_line_items_is_read_to_its_last(self, svc, shop):
        """It read the first 100 line items of an order and no more."""
        first = "gid://shopify/Order/1"
        fake = shop(
            {None: orders_page(order(1, item(42, 1, "1.00"), more_after="li-100"), order(2, item(42, 4, "4.00")))},
            {
                (first, "li-100"): further_items(item(42, 2, "2.00"), item(9, 1, "9.00"), next_after="li-350"),
                (first, "li-350"): further_items(item(42, 3, "3.00")),
            },
        )

        assert await sales(svc) == {"revenue": Decimal("10.00"), "units": 10}
        assert fake.requests == [
            ("orders", {"query": SEARCH}),
            ("order", {"id": first, "after": "li-100"}),
            ("order", {"id": first, "after": "li-350"}),
        ]
        assert "lineItems(first: 250, after: $after)" in " ".join(fake.queries[1].split())

    async def test_an_order_outside_the_range_is_not_read_on(self, svc, shop, caplog):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        fake = shop(
            {None: orders_page(order(1, item(42, 5, "5.00"), created_at="2026-12-01T00:00:00Z", more_after="x"))}
        )

        assert await sales(svc) == {"revenue": Decimal("0"), "units": 0}
        assert len(fake.requests) == 1


# ---------------------------------------------------------------------------
# Never the total of part of the range
# ---------------------------------------------------------------------------


def http_status(status: int) -> httpx.Response:
    return httpx.Response(status)


def json_text(text: str) -> httpx.Response:
    return httpx.Response(200, content=text.encode(), headers={"content-type": "application/json"})


# Requests that fail for good. A 503 after the retries and THROTTLED gave None here too; they
# may pass, and raise SalesDataUnavailableError since R7-A (test_shopify_sales_data_unavailable.py).
# So does a 401 since R8-H: the 401 case here is a 403 now (the GraphQL Admin API's 403: the
# store was marked fraudulent).
# Shopify's text is no longer logged: what its errors say, the codes it documents.
FAILED_REQUESTS = [
    pytest.param(http_status(403), 1, "Shopify answered HTTP 403", id="http-403"),
    pytest.param(
        httpx.Response(200, json={"errors": [{"message": "Access denied for orders field."}]}),
        1,
        "Shopify answered with GraphQL errors: an error without a code",
        id="graphql-error",
    ),
    pytest.param(json_text('{"data": null}'), 1, "it has no data and no errors", id="data-null"),
    pytest.param(
        httpx.Response(200, text="<html>maintenance</html>"), 1, "Shopify's answer is not JSON", id="not-json"
    ),
]

UNREADABLE_PAGES = [
    pytest.param({"orders": None}, "no list of orders", id="orders-null"),
    pytest.param({}, "no list of orders", id="orders-missing"),
    pytest.param({"orders": {"edges": None, "pageInfo": {"hasNextPage": False}}}, "no list of orders", id="edges-null"),
    pytest.param({"orders": {"edges": []}}, "no list of orders", id="page-info-missing"),
    pytest.param({"orders": {"edges": [], "pageInfo": {"hasNextPage": "no"}}}, "no list of orders", id="has-next-text"),
    pytest.param({"orders": {"edges": [{}], "pageInfo": {"hasNextPage": False}}}, "list of orders", id="edge-no-node"),
    pytest.param(
        {"orders": {"edges": [], "pageInfo": {"hasNextPage": True, "endCursor": None}}},
        "more orders but no cursor",
        id="more-without-cursor",
    ),
    pytest.param(orders_page({**order(1, item()), "id": None}), "an order without an id", id="order-without-id"),
    pytest.param(orders_page({**order(1, item()), "createdAt": None}), "no creation time", id="no-created-at"),
    pytest.param(orders_page({**order(1, item()), "createdAt": "soon"}), "no creation time", id="created-at-text"),
    pytest.param(orders_page({**order(1, item()), "lineItems": None}), "no list of line items", id="line-items-null"),
    pytest.param(
        orders_page({**order(1, item()), "lineItems": {"edges": [{"node": item()}]}}),
        "no list of line items",
        id="line-items-without-page-info",
    ),
    pytest.param(
        orders_page({**order(1), "lineItems": {"edges": [], "pageInfo": {"hasNextPage": True}}}),
        "more line items but no cursor",
        id="more-line-items-without-cursor",
    ),
    pytest.param(
        orders_page(order(1, {k: v for k, v in item().items() if k != "product"})),
        "a line item without its product",
        id="line-item-without-product-field",
    ),
    pytest.param(orders_page(order(1, {**item(), "product": {}})), "product has no id", id="product-without-id"),
    pytest.param(orders_page(order(1, item(amount="abc"))), "without an amount", id="amount-not-a-number"),
    pytest.param(orders_page(order(1, item(amount="NaN"))), "without an amount", id="amount-nan"),
    pytest.param(
        orders_page(order(1, {**item(), "originalTotalSet": {"shopMoney": {"amount": 39.98}}})),
        "without an amount",
        id="amount-a-json-number",
    ),
    pytest.param(orders_page(order(1, {**item(), "originalTotalSet": None})), "without an amount", id="no-money"),
    pytest.param(orders_page(order(1, item(quantity="2"))), "without a quantity", id="quantity-text"),
    pytest.param(orders_page(order(1, {**item(), "quantity": True})), "without a quantity", id="quantity-bool"),
    pytest.param(orders_page(order(1, item(quantity=-1))), "without a quantity", id="quantity-negative"),
]


class TestNeverAPartialTotal:
    async def test_more_pages_than_the_bound_give_none(self, svc, shop, caplog, monkeypatch):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        monkeypatch.setattr(svc, "MAX_ORDER_PAGES", 3)
        fake = shop(one_order_pages(5))

        assert await sales(svc) is None
        assert len(fake.requests) == 3  # the bound is not read past
        # "pages of 250 orders": a page asked again for 50 counts as a fifth of one (R8-H; it
        # counted as a whole page, and the text said "pages of orders": R7-A).
        assert logged(caplog) == [
            f"fetch_product_sales_data for shop={SHOP} product=42: the range has more than 3 pages of 250 orders; "
            "no total is returned"
        ]

    async def test_as_many_pages_as_the_bound_give_the_total(self, svc, shop, monkeypatch):
        monkeypatch.setattr(svc, "MAX_ORDER_PAGES", 3)
        shop(one_order_pages(3))

        assert await sales(svc) == {"revenue": Decimal("3.00"), "units": 3}

    def test_the_bounds(self, svc, orders_module):
        """10,000 orders in the range; two fetches end inside the Celery run's 270 s (MAX_SALES_FETCH_SECONDS, R7-A)."""
        mixin = orders_module.ShopifyOrdersMixin
        assert (svc.MAX_ORDER_PAGES, svc.MAX_LINE_ITEM_PAGES) == (mixin.MAX_ORDER_PAGES, mixin.MAX_LINE_ITEM_PAGES)
        assert mixin.MAX_ORDER_PAGES * 250 == 10_000
        assert 2 * orders_module.MAX_SALES_FETCH_SECONDS < 270

    async def test_more_further_line_item_pages_than_the_bound_give_none(self, svc, shop, caplog, monkeypatch):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        monkeypatch.setattr(svc, "MAX_LINE_ITEM_PAGES", 1)
        first = "gid://shopify/Order/1"
        fake = shop(
            {None: orders_page(order(1, item(), more_after="a"))},
            {(first, "a"): further_items(item(), next_after="b"), (first, "b"): further_items(item())},
        )

        assert await sales(svc) is None
        assert len(fake.requests) == 2
        assert "more than 1 further pages of line items; no total is returned" in logged(caplog)[0]

    async def test_the_time_bound_raises(self, svc, shop, caplog, monkeypatch, orders_module):
        """
        The clock reads 0 when the fetch starts and before its first request, 51 s once that
        request is answered and before the second: the second may take 35 s and its answer 5 s,
        past MAX_SALES_FETCH_SECONDS (90 s). It returned None once 60 s had passed
        (TIME_BUDGET_SECONDS). The first request took 51 s, more than the 10 s Shopify gives a
        request: delayed, so the time may not run out next time, and it raises since R7-A
        (test_shopify_sales_data_unavailable.py, which has a range read without a delay: None).
        """
        caplog.set_level(logging.WARNING, logger=LOGGER)
        readings = [0.0, 0.0, 51.0]
        monkeypatch.setattr(orders_module, "monotonic", lambda: readings.pop(0) if len(readings) > 1 else readings[0])
        fake = shop(one_order_pages(2))

        with pytest.raises(orders_module.SalesDataUnavailableError) as raised:
            await sales(svc)

        assert raised.value.reason == orders_module.SalesDataUnavailableError.OUT_OF_TIME
        assert len(fake.requests) == 1
        assert logged(caplog) == [
            f"fetch_product_sales_data for shop={SHOP} product=42 failed on request 2: the time left of the 90 s "
            "a fetch may take does not cover it, and an earlier request was delayed; it was not sent; "
            "the sales may be read later"
        ]

    async def test_the_time_bound_also_bounds_the_line_item_requests(self, svc, shop, monkeypatch, orders_module):
        readings = [0.0, 0.0, 51.0]
        monkeypatch.setattr(orders_module, "monotonic", lambda: readings.pop(0) if len(readings) > 1 else readings[0])
        fake = shop(
            {None: orders_page(order(1, item(), more_after="a"))}, {("gid://shopify/Order/1", "a"): further_items()}
        )

        with pytest.raises(orders_module.SalesDataUnavailableError):
            await sales(svc)
        assert [kind for kind, _ in fake.requests] == ["orders"]

    @pytest.mark.parametrize(("answer", "attempts", "detail"), FAILED_REQUESTS)
    @pytest.mark.parametrize("page", [1, 2])
    async def test_a_failed_request_gives_none(self, svc, shop, caplog, answer, attempts, detail, page):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        pages = one_order_pages(2)
        pages[None if page == 1 else "o1"] = answer
        fake = shop(pages)

        assert await sales(svc) is None
        assert len(fake.requests) == page - 1 + attempts
        (message,) = logged(caplog)
        assert message.startswith(f"fetch_product_sales_data for shop={SHOP} product=42 failed on request {page}: ")
        assert detail in message

    @pytest.mark.parametrize(("answer", "attempts", "detail"), FAILED_REQUESTS)
    async def test_a_failed_request_for_further_line_items_gives_none(self, svc, shop, answer, attempts, detail):
        """It never asked for them: the total of the first 100 line items came back as the order's."""
        fake = shop(
            {None: orders_page(order(1, item(42, 1, "1.00"), more_after="a"))},
            {("gid://shopify/Order/1", "a"): answer},
        )

        assert await sales(svc) is None
        assert len(fake.requests) == 1 + attempts

    @pytest.mark.parametrize(("data", "detail"), UNREADABLE_PAGES)
    @pytest.mark.parametrize("page", [1, 2])
    async def test_an_answer_that_cannot_be_read_gives_none(self, svc, shop, caplog, data, detail, page):
        """An answer without an orders list read as a range without sales; a malformed line item raised or was skipped."""
        caplog.set_level(logging.WARNING, logger=LOGGER)
        pages = one_order_pages(2)
        pages[None if page == 1 else "o1"] = data
        shop(pages)

        assert await sales(svc) is None
        (message,) = logged(caplog)
        assert message.startswith(f"fetch_product_sales_data for shop={SHOP} product=42: Shopify")
        assert detail in message and message.endswith("; no total is returned")

    @pytest.mark.parametrize(
        "data",
        [
            pytest.param({"order": None}, id="order-null"),
            pytest.param({}, id="order-missing"),
            pytest.param({"order": {"lineItems": None}}, id="line-items-null"),
            pytest.param(
                {"order": {"lineItems": {"edges": [{"node": item(amount="x")}], "pageInfo": {"hasNextPage": False}}}},
                id="bad-amount",
            ),
        ],
    )
    async def test_further_line_items_that_cannot_be_read_give_none(self, svc, shop, data):
        shop({None: orders_page(order(1, item(), more_after="a"))}, {("gid://shopify/Order/1", "a"): data})

        assert await sales(svc) is None

    async def test_an_open_circuit_breaker_sends_nothing(self, svc, shop, network, caplog, orders_module):
        """It returned None; a breaker closes again (30 s), so it raises since R7-A."""
        caplog.set_level(logging.WARNING, logger=LOGGER)
        shop(one_order_pages(1))
        registry = importlib.import_module("services.integration.circuit_breaker").circuit_breaker_registry
        breaker = await registry.get(SHOP)
        for _ in range(breaker.config.failure_threshold):
            await breaker.record_failure()

        with pytest.raises(orders_module.SalesDataUnavailableError):
            await sales(svc)
        assert network.sent == []
        assert "the store's circuit breaker is open; nothing was sent" in logged(caplog)[0]


# ---------------------------------------------------------------------------
# The range
# ---------------------------------------------------------------------------


class TestTheRange:
    @pytest.mark.parametrize(
        ("start", "end", "search"),
        [
            pytest.param(START, END, SEARCH, id="utc"),
            pytest.param(
                "2026-11-01T12:34:56.789012+00:00",
                "2026-11-08T12:34:56.789012+00:00",
                "created_at:>='2026-11-01T12:34:56Z' AND created_at:<='2026-11-08T12:34:56Z'",
                id="the-caller-s-isoformat-to-the-second",
            ),
            pytest.param(
                "2026-11-01T04:00:00-08:00",
                "2026-11-02T04:00:00+05:30",
                "created_at:>='2026-11-01T12:00:00Z' AND created_at:<='2026-11-01T22:30:00Z'",
                id="offsets-to-utc",
            ),
            pytest.param(
                "2026-11-01T00:00:00",
                "2026-11-30",
                "created_at:>='2026-11-01T00:00:00Z' AND created_at:<='2026-11-30T00:00:00Z'",
                id="no-offset-is-utc-a-date-its-midnight",
            ),
        ],
    )
    async def test_the_search_is_written_from_the_parsed_range(self, svc, shop, start, end, search):
        fake = shop({None: orders_page()})

        assert await sales(svc, start, end) == {"revenue": Decimal("0"), "units": 0}
        assert fake.requests == [("orders", {"query": search})]

    @pytest.mark.parametrize(
        ("start", "end"),
        [
            pytest.param("2026-11-01T00:00:00Z' OR created_at:>'2000-01-01", END, id="a-quote-in-the-start"),
            pytest.param(START, "2026-11-30T23:59:59Z') OR (id:>0", id="a-quote-in-the-end"),
            pytest.param("yesterday", END, id="not-a-date"),
            pytest.param(START, "", id="empty"),
            pytest.param(START, None, id="none"),
            pytest.param("2026-13-01T00:00:00Z", END, id="no-such-month"),
            pytest.param(END, START, id="start-after-end"),
        ],
    )
    async def test_a_range_that_is_not_two_date_times_in_order_sends_nothing(self, svc, network, caplog, start, end):
        caplog.set_level(logging.WARNING, logger=LOGGER)

        assert await sales(svc, start, end) is None
        assert network.sent == []
        assert logged(caplog) == [
            f"fetch_product_sales_data for shop={SHOP} product=42: the range is not two ISO 8601 date-times, "
            "the first not after the second; nothing was sent"
        ]

    async def test_a_range_of_one_second(self, svc, shop):
        fake = shop({None: orders_page(order(1, item(), created_at="2026-11-15T10:00:00Z"))})

        assert await sales(svc, "2026-11-15T10:00:00.900Z", "2026-11-15T10:00:00.100Z") == {
            "revenue": Decimal("10.00"),
            "units": 1,
        }
        assert fake.requests[0][1]["query"] == (
            "created_at:>='2026-11-15T10:00:00Z' AND created_at:<='2026-11-15T10:00:00Z'"
        )

    async def test_a_baseline_and_the_window_after_it_share_no_order_and_miss_none(self, svc, shop):
        """
        The caller asks for [T - 7 days, T - 1 s] (the baseline) and [T, T + 7 days], T with
        microseconds. Both ends to the whole second: the baseline ends with the second before
        T's, which a whole-second <= takes in whole, and the window starts with T's second.
        Shopify returns createdAt to the second. A shop that ignored the search would return
        both orders to both requests; each is counted in one range only.
        """
        before = order(1, item(42, 1, "1.00"), created_at="2026-11-08T11:59:59Z")
        at = order(2, item(42, 2, "2.00"), created_at="2026-11-08T12:00:00Z")
        fake = shop({None: orders_page(before, at)})

        baseline = await sales(svc, "2026-11-01T12:00:00.250000+00:00", "2026-11-08T11:59:59.250000+00:00")
        window = await sales(svc, "2026-11-08T12:00:00.250000+00:00", "2026-11-15T12:00:00.250000+00:00")

        assert (baseline["units"], window["units"]) == (1, 2)
        assert [variables["query"] for _, variables in fake.requests] == [
            "created_at:>='2026-11-01T12:00:00Z' AND created_at:<='2026-11-08T11:59:59Z'",
            "created_at:>='2026-11-08T12:00:00Z' AND created_at:<='2026-11-15T12:00:00Z'",
        ]

    async def test_orders_outside_the_range_are_not_counted(self, svc, shop, caplog):
        """Shopify ignores a search it cannot read and returns every order (search syntax docs)."""
        caplog.set_level(logging.WARNING, logger=LOGGER)
        shop(
            {
                None: orders_page(
                    order(1, item(42, 1, "1.00"), created_at="2026-10-31T23:59:59Z"),
                    order(2, item(42, 2, "2.00")),
                    order(3, item(42, 4, "4.00"), created_at="2026-12-01T00:00:00Z"),
                )
            }
        )

        assert await sales(svc) == {"revenue": Decimal("2.00"), "units": 2}
        assert logged(caplog) == [
            f"fetch_product_sales_data for shop={SHOP} product=42: Shopify returned 2 orders created outside "
            "the range; they were not counted"
        ]


class TestTheLog:
    async def test_the_token_is_never_logged(self, svc, shop, caplog):
        """
        Even when the text of a GraphQL error repeats it. That text was logged, the token
        replaced; since R7-A none of Shopify's text is: the codes it documents, if any.
        """
        caplog.set_level(logging.DEBUG)
        shop({None: httpx.Response(200, json={"errors": [{"message": f"Invalid API key or access token {TOKEN}"}]})})

        assert await sales(svc) is None
        assert TOKEN not in caplog.text
        assert "Invalid API key" not in caplog.text
        assert "Shopify answered with GraphQL errors: an error without a code" in logged(caplog)[0]
