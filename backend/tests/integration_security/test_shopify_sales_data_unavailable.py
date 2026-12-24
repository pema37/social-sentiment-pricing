"""
fetch_product_sales_data tells "not now" from "never", and takes no longer than
MAX_SALES_FETCH_SECONDS (R7-A, BUG-484 follow-up).

It returned None for every failure, and the outcome measurement
(workers/tasks/outcome_measurement_tasks.py) takes None for "the sales of this range can never
be read": it marks the outcome failed for good. One 503 from Shopify, a throttled request, a
connection reset or the store's circuit breaker open when the nightly run came by, and the
outcome was never measured. Now a failure that may pass raises SalesDataUnavailableError, with
a fixed reason, and None means what it says.

It had no bound either: it started requests for 60 s, and each ran for as long as
RetryableClient made it (4 attempts; httpx's 30 s timeouts apply to each network operation,
not to a request, so a store that answers a byte at a time is never timed out), in a Celery
run limited to 270 s. Now no call takes longer than MAX_SALES_FETCH_SECONDS: before each
request the time left must cover the longest that request may take, and a request still
running at its deadline is cancelled, which the store's circuit breaker does not count.

When the time runs out, a delay says which (R7-A review, 2026-12-15). A range the fetch reads
without a delayed request and still cannot finish is more than one fetch reads, and will be
the next time: None, as for more than MAX_ORDER_PAGES pages. Raising for it kept the outcome
due for ever, first in every nightly run (due outcomes come oldest first), ahead of every
merchant's. After a delayed request (a slow answer, a slow attempt and its retry, a long
rate-limit wait) the time may not run out next time: SalesDataUnavailableError.

An HTTP 401 raises too (CREDENTIALS_REFUSED; R8-H, 2026-12-16): since BUG-496 the store's
access token expires and is refreshed, and a merchant can reconnect the store, so the store may
take the app's credentials again; it gave None. Only the 401: not 402, 403, 404, 423 or 430,
and not ACCESS_DENIED (a missing scope). Not retried, not asked again for 50, and counted by
the store's circuit breaker as before. And a page asked again for 50 counts as a fifth of a
page toward MAX_ORDER_PAGES: as a whole page it brought the cap sooner (R7-A review).

The real service, RetryableClient and transport; the shop is a stand-in behind the `network`
fixture (conftest.py). Two tests run in real time, with the bound scaled down to 1.5 s (3 s,
with a 1 s request deadline, for the answer that never ends).
"""

import asyncio
import importlib
import json
import logging
import random
import re
import socket
import time
import traceback
from decimal import Decimal

import httpx
import pytest

from .graphql_cost import SINGLE_QUERY_MAX_COST, check_request, requested_cost

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN = "shpat_the_merchants_access_token"
LOGGER = "services.integration.shopify_orders"
START, END = "2026-11-01T00:00:00Z", "2026-11-30T23:59:59Z"

# Shopify's text, which no log line and no exception of the fetch may carry: what its errors
# say (for all the fetch knows, a customer's data), an undocumented error code, an order's id.
SHOPIFY_TEXT = "Shopify's own words about order #1001 for jane@example.com"
UNDOCUMENTED_CODE = "A_CODE_THE_DOCS_DO_NOT_LIST"
ORDER_ID = "gid://shopify/Order/450789469-its-own-id"

# A Location httpx is not allowed to read: PinnedTransport refuses the answer (StoreAnswerRefusedError).
UNREADABLE_LOCATION = "https://" + "a" * 300 + ".example/admin/api/2025-10/graphql.json"

REASONS = ("RATE_LIMITED", "SHOPIFY_ERROR", "CONNECTION_FAILED", "CIRCUIT_OPEN", "OUT_OF_TIME", "CREDENTIALS_REFUSED")
# Raised by the measurement task before a fetch (BUG-618): tests/test_outcome_measurement_stores.py.
REASONS_OF_THE_TASK = ("TOKEN_UNUSABLE", "NOT_CONNECTED")
# A WooCommerce store's (woocommerce_orders.py): test_woocommerce_sales_data.py.
REASONS_OF_WOOCOMMERCE = ("STORE_ERROR",)

# What Shopify answers a request whose access token it does not take (HTTP 401), here with its text and the token.
UNAUTHORIZED = httpx.Response(
    401, json={"errors": f"[API] Invalid API key or access token (unrecognized login) {SHOPIFY_TEXT} {TOKEN}"}
)


def item(product: int | None = 42, quantity: int = 1, amount: str = "1.00") -> dict:
    return {
        "quantity": quantity,
        "product": None if product is None else {"id": f"gid://shopify/Product/{product}"},
        "originalTotalSet": {"shopMoney": {"amount": amount}},
    }


def connection(nodes: list, end_cursor: str | None = None) -> dict:
    return {
        "edges": [{"node": node} for node in nodes],
        "pageInfo": {"hasNextPage": end_cursor is not None, "endCursor": end_cursor},
    }


def order(number: int, *items: dict, more_after: str | None = None) -> dict:
    return {
        "id": f"gid://shopify/Order/{number}",
        "createdAt": "2026-11-15T10:00:00Z",
        "lineItems": connection(list(items), more_after),
    }


def orders_page(*orders: dict, next_after: str | None = None) -> dict:
    return {"orders": connection(list(orders), next_after)}


def endless(number: int, variables: dict) -> dict:
    """Page `number` of a range whose pages never end: one order of one unit (1.00), and a cursor on."""
    return orders_page(order(number, item()), next_after=f"o{number}")


def failing_first(*answers):
    """Orders for a Shop: the first requests get `answers`, each in turn; every request after them a page of `endless`."""

    def orders(number: int, variables: dict):
        return answers[number - 1] if number <= len(answers) else endless(number, variables)

    return orders


def taking(clock, *seconds: float, then: float):
    """after_each for a Shop: each request answered moves `clock` on by the next of `seconds`, once they are spent by `then`."""
    left = list(seconds)

    def after_each() -> None:
        clock.now += left.pop(0) if left else then

    return after_each


class Raise:
    """A failure on the way: each request it answers raises a new `kind`, whose text is Shopify's and the token."""

    def __init__(self, kind: type[httpx.RequestError]):
        self.kind = kind

    def __repr__(self) -> str:
        return self.kind.__name__


class Shop:
    """
    The shop's Admin GraphQL API. Each orders request gets the next of `orders` (the last one
    repeating), or orders(number, variables) when it is a function; each request for an
    order's further line items the next of `further`. An answer is the data of the answer, an
    httpx.Response to send as it is, or a Raise. Every request is recorded as (kind, page size,
    variables). `clock`: a fake clock each request moves on by `seconds`; `after_each`: run
    after each request is answered.
    """

    def __init__(self, orders, further=None, clock=None, seconds: float = 0.0, after_each=None):
        self.orders = orders
        self.further = list(further or [])
        self.clock = clock
        self.seconds = seconds
        self.after_each = after_each
        self.requests: list[tuple[str, int, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        query, variables = " ".join(body["query"].split()), body.get("variables") or {}
        if "orders(" in query:
            kind, size = "orders", int(re.search(r"orders\(first: (\d+),", query).group(1))
            done = sum(1 for k, _, _ in self.requests if k == "orders")
            answer = self.orders(done + 1, variables) if callable(self.orders) else self._next(self.orders)
        else:
            kind, size = "order", int(re.search(r"lineItems\(first: (\d+), after", query).group(1))
            answer = self._next(self.further)
        self.requests.append((kind, size, variables))
        if self.clock is not None:
            self.clock.now += self.seconds
        if self.after_each is not None:
            self.after_each()
        if isinstance(answer, Raise):
            raise answer.kind(f"{SHOPIFY_TEXT} {TOKEN}")
        if isinstance(answer, httpx.Response):
            return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)
        return httpx.Response(200, json={"data": answer})

    @staticmethod
    def _next(answers: list):
        return answers.pop(0) if len(answers) > 1 else answers[0]


class Clock:
    """A monotonic clock that moves only when told to."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class RecordingAsyncio:
    """The asyncio module, with timeout() replaced (the deadlines it is asked for are recorded)."""

    def __init__(self, timeout):
        self.timeout = timeout

    def __getattr__(self, name: str):
        return getattr(asyncio, name)


@pytest.fixture
def orders_module():
    return importlib.import_module("services.integration.shopify_orders")


@pytest.fixture
def unavailable(orders_module):
    return orders_module.SalesDataUnavailableError


@pytest.fixture
def svc(network):
    return importlib.import_module("services.integration.shopify_service").ShopifyService()


@pytest.fixture
def shop(network):
    def install(orders, further=None, **kwargs) -> Shop:
        fake = Shop(orders, further, **kwargs)
        network.answer("POST", GRAPHQL_URL, fake)
        return fake

    return install


@pytest.fixture
def rate_limit():
    return importlib.import_module("services.integration.rate_limit")


@pytest.fixture
async def breaker(network):
    """The store's circuit breaker, the one RetryableClient and every other caller of the store use."""
    registry = importlib.import_module("services.integration.circuit_breaker").circuit_breaker_registry
    return await registry.get(SHOP)


async def sales(svc, product: str = "42"):
    return await svc.fetch_product_sales_data(SHOP, TOKEN, product, START, END)


def warnings_of_the_fetch(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno >= logging.WARNING]


def assert_nothing_of_shopify_logged(caplog) -> None:
    logged = "\n".join(f"{record.getMessage()} {record.exc_text or ''}" for record in caplog.records)
    for text in (TOKEN, SHOPIFY_TEXT, UNDOCUMENTED_CODE, ORDER_ID):
        assert text not in logged


def assert_a_fixed_reason_and_nothing_else(error, unavailable) -> None:
    assert type(error) is unavailable
    assert error.reason in {getattr(unavailable, name) for name in REASONS}
    assert error.args == (error.reason,) and str(error) == error.reason
    # Raised on its own: no exception it was raised for comes with it, nor that one's text.
    assert error.__cause__ is None and error.__context__ is None
    shown = "".join(traceback.format_exception(error)) + repr(error)
    for text in (TOKEN, SHOPIFY_TEXT, SHOP):
        assert text not in shown


def http_status(status: int, **kwargs) -> httpx.Response:
    return httpx.Response(status, **kwargs)


def graphql_errors(*codes: str | None) -> httpx.Response:
    """An answer with an error per code (None: an error without one), each in Shopify's words, which repeat the token."""
    errors = [
        {"message": f"{SHOPIFY_TEXT} {TOKEN}"} | ({} if code is None else {"extensions": {"code": code}})
        for code in codes
    ]
    return httpx.Response(200, json={"errors": errors})


def json_body(content: str) -> httpx.Response:
    return httpx.Response(200, content=content.encode(), headers={"content-type": "application/json"})


# (answer, attempts at it, attempts at the page of 50 asked for after it, the reason, what is logged)
UNAVAILABLE = [
    # Neither retried nor asked again for 50: the same token would get the same answer at once.
    pytest.param(UNAUTHORIZED, 1, 0, "CREDENTIALS_REFUSED", "Shopify answered HTTP 401", id="http-401"),
    pytest.param(http_status(408), 2, 0, "SHOPIFY_ERROR", "Shopify answered HTTP 408", id="http-408"),
    pytest.param(http_status(429), 2, 0, "RATE_LIMITED", "Shopify answered HTTP 429", id="http-429"),
    pytest.param(http_status(500), 2, 2, "SHOPIFY_ERROR", "Shopify answered HTTP 500", id="http-500"),
    pytest.param(http_status(501), 1, 1, "SHOPIFY_ERROR", "Shopify answered HTTP 501", id="http-501"),
    pytest.param(http_status(502), 2, 2, "SHOPIFY_ERROR", "Shopify answered HTTP 502", id="http-502"),
    pytest.param(http_status(503), 2, 2, "SHOPIFY_ERROR", "Shopify answered HTTP 503", id="http-503"),
    pytest.param(http_status(504), 2, 2, "SHOPIFY_ERROR", "Shopify answered HTTP 504", id="http-504"),
    pytest.param(http_status(530), 1, 1, "SHOPIFY_ERROR", "Shopify answered HTTP 530", id="http-530"),
    pytest.param(http_status(540), 1, 1, "SHOPIFY_ERROR", "Shopify answered HTTP 540", id="http-540"),
    pytest.param(graphql_errors("THROTTLED"), 1, 0, "RATE_LIMITED", "GraphQL errors: THROTTLED", id="throttled"),
    pytest.param(
        graphql_errors("THROTTLED", "ACCESS_DENIED"),
        1,
        0,
        "RATE_LIMITED",
        "GraphQL errors: THROTTLED, ACCESS_DENIED",
        id="throttled-with-another-error",
    ),
    pytest.param(
        graphql_errors("INTERNAL_SERVER_ERROR"),
        1,
        1,
        "SHOPIFY_ERROR",
        "GraphQL errors: INTERNAL_SERVER_ERROR",
        id="internal-server-error",
    ),
    pytest.param(
        graphql_errors("INTERNAL_SERVER_ERROR", "INTERNAL_SERVER_ERROR"),
        1,
        1,
        "SHOPIFY_ERROR",
        "GraphQL errors: INTERNAL_SERVER_ERROR",
        id="internal-server-errors",
    ),
    pytest.param(Raise(httpx.ConnectError), 2, 0, "CONNECTION_FAILED", "failed (ConnectError)", id="connect-error"),
    pytest.param(Raise(httpx.ReadTimeout), 2, 0, "CONNECTION_FAILED", "failed (ReadTimeout)", id="read-timeout"),
    pytest.param(Raise(httpx.ReadError), 1, 0, "CONNECTION_FAILED", "failed (ReadError)", id="read-error"),
    pytest.param(
        Raise(httpx.RemoteProtocolError), 1, 0, "CONNECTION_FAILED", "failed (RemoteProtocolError)", id="protocol-error"
    ),
    pytest.param(
        http_status(302, headers={"Location": UNREADABLE_LOCATION}),
        1,
        0,
        "CONNECTION_FAILED",
        "failed (StoreAnswerRefusedError)",
        id="redirect-refused-unread",
    ),
]

# (answer, attempts at it, what is logged)
NEVER = [
    pytest.param(http_status(302, headers={"Location": "/elsewhere"}), 1, "Shopify answered HTTP 302", id="redirect"),
    *(
        # Not 401, which raises since R8-H (UNAVAILABLE): only the 401 does.
        pytest.param(http_status(s), 1, f"Shopify answered HTTP {s}", id=f"http-{s}")
        for s in (400, 402, 403, 404, 423, 430)
    ),
    pytest.param(graphql_errors("ACCESS_DENIED"), 1, "GraphQL errors: ACCESS_DENIED", id="access-denied"),
    pytest.param(graphql_errors("SHOP_INACTIVE"), 1, "GraphQL errors: SHOP_INACTIVE", id="shop-inactive"),
    pytest.param(graphql_errors("MAX_COST_EXCEEDED"), 1, "GraphQL errors: MAX_COST_EXCEEDED", id="max-cost-exceeded"),
    pytest.param(graphql_errors(UNDOCUMENTED_CODE), 1, "GraphQL errors: an undocumented code", id="undocumented-code"),
    pytest.param(graphql_errors(None), 1, "GraphQL errors: an error without a code", id="no-code"),
    pytest.param(
        graphql_errors("INTERNAL_SERVER_ERROR", "ACCESS_DENIED"),
        1,
        "GraphQL errors: INTERNAL_SERVER_ERROR, ACCESS_DENIED",
        id="internal-server-error-with-another",
    ),
    pytest.param(
        graphql_errors("INTERNAL_SERVER_ERROR", None),
        1,
        "GraphQL errors: INTERNAL_SERVER_ERROR, an error without a code",
        id="internal-server-error-with-one-without-a-code",
    ),
    pytest.param(
        httpx.Response(200, json={"errors": f"{SHOPIFY_TEXT} {TOKEN}"}),
        1,
        "GraphQL error: the answer's errors cannot be read (not a list of objects)",
        id="errors-not-a-list",
    ),
    pytest.param(json_body('{"data": null}'), 1, "it has no data and no errors", id="data-null"),
    pytest.param(json_body("[1, 2]"), 1, "GraphQL answer cannot be read: it is not a JSON object", id="not-an-object"),
    pytest.param(json_body('{"data": [1]}'), 1, "its data is not a JSON object", id="data-not-an-object"),
    pytest.param(
        httpx.Response(200, text=f"<html>{SHOPIFY_TEXT} {TOKEN}</html>"),
        1,
        "Shopify's answer is not JSON",
        id="not-json",
    ),
]

WHERE = ["the first page", "the second page", "an order's further line items"]


def a_shop_failing_at(shop, where: str, answer) -> Shop:
    if where == "the first page":
        return shop([answer])
    if where == "the second page":
        return shop([orders_page(order(1, item()), next_after="o1"), answer])
    return shop([orders_page(order(1, item(), more_after="li-100"))], [answer])


def requests_made(where: str, attempts: int, smaller: int = 0) -> int:
    """A page of orders that Shopify could not answer for 250 is asked for 50; an order's further line items are not."""
    if where == "the first page":
        return attempts + smaller
    if where == "the second page":
        return 1 + attempts + smaller
    return 1 + attempts


# ---------------------------------------------------------------------------
# Not now (SalesDataUnavailableError) or never (None)
# ---------------------------------------------------------------------------


class TestNotNowOrNever:
    @pytest.mark.parametrize(("answer", "attempts", "smaller", "reason", "detail"), UNAVAILABLE)
    @pytest.mark.parametrize("where", WHERE)
    async def test_a_failure_that_may_pass_raises(
        self, svc, shop, caplog, unavailable, answer, attempts, smaller, reason, detail, where
    ):
        caplog.set_level(logging.DEBUG)
        fake = a_shop_failing_at(shop, where, answer)

        with pytest.raises(unavailable) as raised:
            await sales(svc)

        assert raised.value.reason == getattr(unavailable, reason)
        assert_a_fixed_reason_and_nothing_else(raised.value, unavailable)
        assert len(fake.requests) == requests_made(where, attempts, smaller)
        (warning,) = warnings_of_the_fetch(caplog)
        assert warning.startswith(f"fetch_product_sales_data for shop={SHOP} product=42 failed on request ")
        assert detail in warning and warning.endswith("; the sales may be read later")
        assert_nothing_of_shopify_logged(caplog)

    @pytest.mark.parametrize(("answer", "attempts", "detail"), NEVER)
    @pytest.mark.parametrize("where", WHERE)
    async def test_a_failure_that_will_not_pass_gives_none(self, svc, shop, caplog, answer, attempts, detail, where):
        caplog.set_level(logging.DEBUG)
        fake = a_shop_failing_at(shop, where, answer)

        assert await sales(svc) is None
        assert len(fake.requests) == requests_made(where, attempts)
        (warning,) = warnings_of_the_fetch(caplog)
        assert warning.startswith(f"fetch_product_sales_data for shop={SHOP} product=42 failed on request ")
        assert detail in warning and warning.endswith("; no total is returned")
        assert_nothing_of_shopify_logged(caplog)

    async def test_an_open_circuit_breaker_raises_and_sends_nothing(
        self, svc, shop, network, breaker, caplog, unavailable
    ):
        caplog.set_level(logging.DEBUG)
        shop([orders_page()])
        for _ in range(breaker.config.failure_threshold):
            await breaker.record_failure()

        with pytest.raises(unavailable) as raised:
            await sales(svc)

        assert raised.value.reason == unavailable.CIRCUIT_OPEN
        assert_a_fixed_reason_and_nothing_else(raised.value, unavailable)  # CircuitOpenError's text names the store
        assert network.sent == []
        assert warnings_of_the_fetch(caplog) == [
            f"fetch_product_sales_data for shop={SHOP} product=42 failed on request 1: the store's circuit breaker "
            "is open; nothing was sent; the sales may be read later"
        ]

    async def test_a_shop_host_that_does_not_resolve_raises(self, svc, shop, network, unavailable):
        """Shopify's DNS answers for every shop: a failed lookup is a failure on the way (ShopLookupFailedError)."""
        shop([orders_page()])
        network.resolve_in_turn(SHOP, socket.gaierror(socket.EAI_AGAIN, "temporary failure"))

        with pytest.raises(unavailable) as raised:
            await sales(svc)

        assert raised.value.reason == unavailable.CONNECTION_FAILED
        assert network.sent == []
        assert network.lookups == [SHOP] * 2  # the request and its one retry

    async def test_a_shop_host_with_an_address_that_is_not_public_gives_none(self, svc, shop, network, breaker, caplog):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        shop([orders_page()])
        network.resolve(SHOP, "10.0.0.5")

        assert await sales(svc) is None
        assert network.sent == [] and network.lookups == [SHOP]
        assert breaker.get_status()["failure_count"] == 0  # a refused address says nothing of the store
        assert (
            "the shop's address was refused (StoreUrlNotAllowedError); nothing was sent"
            in warnings_of_the_fetch(caplog)[0]
        )

    async def test_shopify_s_text_in_an_answer_that_cannot_be_read_is_not_logged(self, svc, shop, caplog):
        """The order's id came into the log with the reason an order could not be read."""
        caplog.set_level(logging.DEBUG)
        shop([orders_page({**order(1, item()), "id": ORDER_ID, "createdAt": f"{SHOPIFY_TEXT} {TOKEN}"})])

        assert await sales(svc) is None
        assert "no creation time" in warnings_of_the_fetch(caplog)[0]
        assert_nothing_of_shopify_logged(caplog)

    async def test_a_401_raises_that_the_store_refused_the_app_s_credentials(
        self, svc, shop, breaker, caplog, unavailable
    ):
        """
        It gave None, and the outcome was marked failed for good. "An expired access token
        also returns this status" (shopify.dev/docs/api/usage/response-codes, 2026-12-16): the
        token is refreshed (BUG-496), or the merchant reconnects the store, before a later try.
        """
        caplog.set_level(logging.DEBUG)
        fake = shop([UNAUTHORIZED])

        with pytest.raises(unavailable) as raised:
            await sales(svc)

        assert raised.value.reason == unavailable.CREDENTIALS_REFUSED == "the store refused the app's credentials"
        assert_a_fixed_reason_and_nothing_else(raised.value, unavailable)
        assert [size for _, size, _ in fake.requests] == [250]  # no retry, no page of 50
        assert warnings_of_the_fetch(caplog) == [
            f"fetch_product_sales_data for shop={SHOP} product=42 failed on request 1: Shopify answered HTTP 401; "
            "the sales may be read later"
        ]
        assert_nothing_of_shopify_logged(caplog)
        assert breaker.get_status()["failure_count"] == 1  # see TestTheStoresCircuitBreaker

    def test_the_reasons_are_fixed_texts(self, unavailable):
        reasons = {name: value for name, value in vars(unavailable).items() if name.isupper()}
        assert set(reasons) == {*REASONS, *REASONS_OF_THE_TASK, *REASONS_OF_WOOCOMMERCE}
        assert len(set(reasons.values())) == len(reasons)
        assert all(isinstance(value, str) and value for value in reasons.values())

    async def test_the_last_request_s_failure_decides(self, svc, shop, unavailable):
        """A page Shopify could not answer for 250 orders, asked for 50: what that answer says decides."""
        fake = shop([http_status(503), http_status(503), graphql_errors("ACCESS_DENIED")])

        assert await sales(svc) is None
        assert [size for _, size, _ in fake.requests] == [250, 250, 50]


# ---------------------------------------------------------------------------
# A page Shopify could not answer for 250 orders is asked for 50
# ---------------------------------------------------------------------------


class TestASmallerPage:
    """
    "a large page of objects that each have many related records can return an
    INTERNAL_SERVER_ERROR error or a 5xx status code. If this happens, then request fewer
    objects per page" (shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits, 2026-12-14).
    """

    @pytest.mark.parametrize(
        ("failure", "sizes"),
        [
            pytest.param([http_status(503)] * 2, [250, 250, 50, 250], id="http-503-after-its-retry"),
            pytest.param([http_status(500)] * 2, [250, 250, 50, 250], id="http-500-after-its-retry"),
            pytest.param([graphql_errors("INTERNAL_SERVER_ERROR")], [250, 50, 250], id="internal-server-error"),
        ],
    )
    async def test_the_page_is_asked_for_50_orders_from_the_same_cursor(self, svc, shop, caplog, failure, sizes):
        caplog.set_level(logging.DEBUG)
        fake = shop(
            [
                *failure,
                orders_page(order(1, item(42, 2, "2.00")), next_after="o1"),
                orders_page(order(2, item(42, 1, "1.00"))),
            ]
        )

        assert await sales(svc) == {"revenue": Decimal("3.00"), "units": 3}
        assert [size for _, size, _ in fake.requests] == sizes
        assert [variables.get("after") for _, _, variables in fake.requests] == [None] * (len(sizes) - 1) + ["o1"]
        assert warnings_of_the_fetch(caplog) == []
        (info,) = [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.INFO]
        assert info.startswith(
            f"fetch_product_sales_data for shop={SHOP} product=42: Shopify could not answer request "
        )
        assert info.endswith("for 250 orders; asking for 50, from the same cursor")
        assert_nothing_of_shopify_logged(caplog)

    async def test_a_later_page_keeps_its_cursor(self, svc, shop):
        fake = shop(
            [
                orders_page(order(1, item()), next_after="o1"),
                graphql_errors("INTERNAL_SERVER_ERROR"),
                orders_page(order(2, item())),
            ]
        )

        assert await sales(svc) == {"revenue": Decimal("2.00"), "units": 2}
        assert [(size, variables.get("after")) for _, size, variables in fake.requests] == [
            (250, None),
            (250, "o1"),
            (50, "o1"),
        ]

    @pytest.mark.parametrize(
        ("failure", "raises"),
        [
            pytest.param(http_status(429), True, id="http-429"),
            pytest.param(UNAUTHORIZED, True, id="http-401"),
            pytest.param(http_status(404), False, id="http-404"),
            pytest.param(graphql_errors("THROTTLED"), True, id="throttled"),
            pytest.param(graphql_errors("ACCESS_DENIED"), False, id="access-denied"),
            pytest.param(Raise(httpx.ConnectError), True, id="connect-error"),
        ],
    )
    async def test_other_failures_are_not_asked_again(self, svc, shop, unavailable, failure, raises):
        fake = shop([failure])

        if raises:
            with pytest.raises(unavailable):
                await sales(svc)
        else:
            assert await sales(svc) is None
        assert {size for _, size, _ in fake.requests} == {250}

    async def test_a_page_of_50_counts_as_a_fifth_of_a_page_toward_the_cap(self, svc, shop, monkeypatch):
        """
        The cap is pages of 250 orders (MAX_ORDER_PAGES x 250 = 10,000). A page asked again for
        50 counted as a whole page: with the cap at 2, these three pages (300 orders asked for
        before the last) gave None, "more than 2 pages of orders" (R7-A review).
        """
        monkeypatch.setattr(svc, "MAX_ORDER_PAGES", 2)
        fake = shop(
            [
                graphql_errors("INTERNAL_SERVER_ERROR"),
                orders_page(order(1, item()), next_after="o1"),
                orders_page(order(2, item()), next_after="o2"),
                orders_page(order(3, item())),
            ]
        )

        assert await sales(svc) == {"revenue": Decimal("3.00"), "units": 3}
        assert [size for _, size, _ in fake.requests] == [250, 50, 250, 250]

    async def test_pages_of_50_reach_the_cap_after_as_many_orders(self, svc, shop, monkeypatch, caplog):
        """Every page asked again for 50: the cap of 2 pages of 250 is reached after 10 of them, not 2."""
        caplog.set_level(logging.WARNING, logger=LOGGER)
        monkeypatch.setattr(svc, "MAX_ORDER_PAGES", 2)

        def orders(number: int, variables: dict):
            """Each page of 250 (the odd requests) cannot be answered; each page of 50 has a next one."""
            return graphql_errors("INTERNAL_SERVER_ERROR") if number % 2 else endless(number, variables)

        fake = shop(orders)

        assert await sales(svc) is None
        assert [size for _, size, _ in fake.requests] == [250, 50] * 10
        assert warnings_of_the_fetch(caplog) == [
            f"fetch_product_sales_data for shop={SHOP} product=42: the range has more than 2 pages of 250 orders; "
            "no total is returned"
        ]

    def test_the_page_sizes_are_those_the_queries_ask_for(self, orders_module):
        mixin = orders_module.ShopifyOrdersMixin
        assert (orders_module._PAGE_ORDERS, orders_module._SMALLER_PAGE_ORDERS) == (250, 50)
        assert "orders(first: 250," in mixin._ORDERS_QUERY
        assert "orders(first: 50," in mixin._SMALLER_ORDERS_QUERY

    def test_the_page_of_50_is_a_valid_request_and_costs_less(self, orders_module):
        mixin = orders_module.ShopifyOrdersMixin
        variables = {
            "query": "created_at:>='2026-11-01T00:00:00Z' AND created_at:<='2026-11-30T23:59:59Z'",
            "after": "o1",
        }

        check_request(mixin._SMALLER_ORDERS_QUERY, variables)
        assert mixin._ORDERS_QUERY.replace("orders(first: 250,", "orders(first: 50,") == mixin._SMALLER_ORDERS_QUERY
        # 2 + max(1, floor(2 ln 50)) x 40 + 1, against 2 + floor(2 ln 250) x 40 + 1 (graphql_cost.py)
        assert requested_cost(mixin._SMALLER_ORDERS_QUERY, variables) == 283
        assert requested_cost(mixin._ORDERS_QUERY, variables) == 443 <= SINGLE_QUERY_MAX_COST


# ---------------------------------------------------------------------------
# The bound: MAX_SALES_FETCH_SECONDS
# ---------------------------------------------------------------------------


class TestTheBound:
    def test_the_bound_is_what_the_fetch_s_own_settings_add_up_to(self, orders_module, rate_limit):
        """Recomputed from the settings the fetch's requests are sent with, not a number of its own."""
        config = orders_module.SALES_FETCH_RETRY_CONFIG
        timeout = orders_module.SALES_FETCH_TIMEOUT_SECONDS
        # A request: each attempt one timeout, each pause before a retry at most max_delay.
        request = (config.max_retries + 1) * timeout + config.max_retries * config.max_delay
        assert (config.max_retries, config.max_delay, timeout, request) == (1, 5.0, 15.0, 35.0)
        assert request == orders_module._REQUEST_SECONDS

        bound = orders_module._START_SECONDS + rate_limit.MAX_WAIT_SECONDS + request + orders_module._ANSWER_SECONDS
        assert orders_module.MAX_SALES_FETCH_SECONDS == bound == 90.0
        # The first request is always sent, whatever the rate limit makes it wait first.
        assert rate_limit.MAX_WAIT_SECONDS + request + orders_module._ANSWER_SECONDS <= bound
        # The baseline and the window of an outcome fit in one Celery run (270 s soft limit).
        assert 2 * bound < 270

    def test_no_pause_between_attempts_is_longer_than_its_share(self, orders_module):
        """retry.calculate_backoff_delay caps every pause at max_delay, a rate-limited one (429) too."""
        retry = importlib.import_module("services.integration.retry")
        config = orders_module.SALES_FETCH_RETRY_CONFIG
        random.seed(484)
        pauses = [
            retry.calculate_backoff_delay(attempt, config, limited)
            for attempt in range(config.max_retries)
            for limited in (False, True)
            for _ in range(200)
        ]
        assert min(pauses) >= 0 and max(pauses) <= config.max_delay

    async def test_the_requests_go_with_those_settings_and_no_breaker_of_the_client_s_own(
        self, svc, shop, orders_module, monkeypatch
    ):
        shop([orders_page()])
        made = []
        real = orders_module.RetryableClient

        def record(*args, **kwargs):
            made.append(real(*args, **kwargs))
            return made[-1]

        monkeypatch.setattr(orders_module, "RetryableClient", record)

        await sales(svc)

        (client,) = made
        assert (client.store_url, client.platform) == (SHOP, "shopify")
        assert client.retry_config is orders_module.SALES_FETCH_RETRY_CONFIG
        assert client.timeout == orders_module.SALES_FETCH_TIMEOUT_SECONDS
        assert client.use_circuit_breaker is False  # the store's breaker is put around each request: see below

    async def test_no_request_is_sent_that_the_time_left_does_not_cover(
        self, svc, shop, orders_module, monkeypatch, caplog, unavailable
    ):
        """
        Each request takes 20 s. Before the 4th, 60 s have passed: it could take 35 s more, and
        reading its answer 5 s, past the 90 s. (20 s is more than the 10 s Shopify gives a
        request: each was delayed, so the time may not run out next time; see TestRunningOutOfTime.)
        """
        caplog.set_level(logging.WARNING, logger=LOGGER)
        clock = Clock()
        monkeypatch.setattr(orders_module, "monotonic", clock)
        started = clock.now
        fake = shop(endless, clock=clock, seconds=20.0)

        with pytest.raises(unavailable) as raised:
            await sales(svc)

        assert raised.value.reason == unavailable.OUT_OF_TIME
        assert len(fake.requests) == 3
        assert clock.now - started == 60.0 <= orders_module.MAX_SALES_FETCH_SECONDS
        assert warnings_of_the_fetch(caplog) == [
            f"fetch_product_sales_data for shop={SHOP} product=42 failed on request 4: the time left of the 90 s "
            "a fetch may take does not cover it, and an earlier request was delayed; it was not sent; "
            "the sales may be read later"
        ]

    async def test_the_line_item_requests_are_bounded_too(self, svc, shop, orders_module, monkeypatch, unavailable):
        clock = Clock()
        monkeypatch.setattr(orders_module, "monotonic", clock)
        fake = shop(
            [orders_page(order(1, item(), more_after="a"))],
            [{"order": {"lineItems": connection([item()], "b")}}],
            clock=clock,
            seconds=30.0,
        )

        with pytest.raises(unavailable):
            await sales(svc)

        assert [kind for kind, _, _ in fake.requests] == ["orders", "order"]  # sent at 0 s and 30 s; not at 60 s

    @pytest.mark.parametrize(
        ("limited_for", "requests"),
        [
            pytest.param(None, 2, id="no-wait"),
            pytest.param(29.0, 1, id="a-29-s-wait-is-counted"),
            pytest.param(600.0, 2, id="a-wait-past-the-cap-is-not-made-so-not-counted"),
        ],
    )
    async def test_the_rate_limit_wait_before_a_request_is_counted(
        self, svc, shop, orders_module, rate_limit, monkeypatch, unavailable, limited_for, requests
    ):
        """
        Each request takes 30 s; after the first, the store is rate limited for `limited_for`
        seconds. The second request: 30 + 35 + 5 = 70 s fit; 30 + 29 + 35 + 5 = 99 do not.
        RetryableClient does not wait at all for more than MAX_WAIT_SECONDS (30 s).
        """
        clock = Clock()
        monkeypatch.setattr(orders_module, "monotonic", clock)

        def limit():
            if limited_for is not None:
                rate_limit.rate_limit_tracker._states[SHOP].mark_rate_limited(limited_for)

        fake = shop(endless, clock=clock, seconds=30.0, after_each=limit)

        with pytest.raises(unavailable) as raised:
            await sales(svc)

        assert raised.value.reason == unavailable.OUT_OF_TIME
        assert len(fake.requests) == requests
        rate_limit.asyncio.sleep.assert_not_awaited()  # RetryableClient made no wait either

    async def test_a_request_s_deadline_takes_in_its_rate_limit_wait(
        self, svc, shop, orders_module, rate_limit, monkeypatch
    ):
        await rate_limit.rate_limit_tracker.mark_rate_limited(SHOP, 20)
        deadlines = []
        real_timeout = asyncio.timeout

        def timeout(seconds):
            deadlines.append(seconds)
            return real_timeout(seconds)

        monkeypatch.setattr(orders_module, "asyncio", RecordingAsyncio(timeout))
        shop([orders_page()])

        assert await sales(svc) == {"revenue": Decimal("0"), "units": 0}
        (deadline,) = deadlines
        assert 19.0 < deadline - orders_module._REQUEST_SECONDS <= 20.0
        ((waited,), _) = rate_limit.asyncio.sleep.await_args
        assert 19.0 < waited <= 20.0  # the wait RetryableClient made, inside that deadline

    def test_the_largest_page_is_read_within_the_time_left_for_it(self, orders_module):
        """
        _ANSWER_SECONDS covers the work after the last request: 250 orders of 100 line items,
        read and added up. Timed in CPU time (time.process_time), which a loaded machine
        stretches far less than the wall clock, against the whole time left for it: 0.11-0.17 s
        here, 0.19-0.30 s under a coverage tracer (CI runs pytest --cov), 2026-12-15. The wall
        clock against a fifth of the budget failed under load (2.1 s, 1.5 s: R7-A review).
        """
        line_items = [item(42 if number % 2 else 7) for number in range(100)]
        page = json.dumps({"data": orders_page(*(order(n, *line_items) for n in range(250)))}).encode()
        start, end = orders_module._instant(START), orders_module._instant(END)
        sales_of_the_range = orders_module._Sales("gid://shopify/Product/42", "42", start, end)

        started = time.process_time()
        orders, _ = orders_module._connection(json.loads(page)["data"]["orders"], "orders")
        for each in orders:
            sales_of_the_range.add_order(each)
        took = time.process_time() - started

        assert sales_of_the_range.units == 250 * 50
        assert took < orders_module._ANSWER_SECONDS


# ---------------------------------------------------------------------------
# Running out of time: a range too large for one fetch (None), or a delay (raises)
# ---------------------------------------------------------------------------

# Each request is answered 2 s after it is sent, once the first ones are: a request is sent
# while at most 50 s have passed (it may take 35 s, and its answer 5 s, of the 90 s). An order
# whose further line items never end, as orders that never end, has more pages than the time
# reaches (MAX_LINE_ITEM_PAGES and MAX_ORDER_PAGES are 40).
# (orders, further line items, the seconds the first attempts take, the requests sent, the attempts made)
WITHOUT_A_DELAY = [
    pytest.param(endless, None, (), 26, 26, id="pages-of-orders"),
    pytest.param(
        [orders_page(order(1, item(), more_after="a"))],
        [{"order": {"lineItems": connection([item()], "b")}}],
        (),
        26,
        26,
        id="pages-of-an-order-s-line-items",
    ),
    pytest.param(endless, None, (10.0,), 22, 22, id="an-answer-in-exactly-the-10-s-shopify-gives-it"),
    pytest.param(
        failing_first(http_status(503), http_status(503)),
        None,
        (0.5, 0.5),
        26,
        27,
        id="a-page-asked-for-50-after-two-quick-503s",
    ),
]

AFTER_A_DELAY = [
    pytest.param(endless, None, (10.5,), 21, 21, id="an-answer-slower-than-the-10-s-shopify-gives-it"),
    pytest.param(failing_first(http_status(504)), None, (9.0,), 21, 22, id="a-slow-504-and-its-retry"),
    pytest.param(
        failing_first(http_status(504), http_status(504)),
        None,
        (6.0, 6.0),
        21,
        22,
        id="a-page-asked-for-50-after-slow-504s",
    ),
    pytest.param(
        [orders_page(order(1, item(), more_after="a"))],
        [{"order": {"lineItems": connection([item()], "b")}}],
        (2.0, 11.0),
        21,
        21,
        id="a-slow-answer-for-an-order-s-further-line-items",
    ),
]


class TestRunningOutOfTime:
    """
    The time running out is not "Shopify cannot answer now" in itself. A range read without a
    delayed request that the time left still does not cover is more than one fetch reads at the
    pace Shopify answers, and the next fetch reads the same orders at the same pace: None, as
    for more than MAX_ORDER_PAGES pages. Raising for it (R7-A) kept such an outcome due for
    ever, first in every nightly run: the due outcomes come oldest first, every merchant's
    together, and a run fits two or three fetches of 90 s (R7-A review). A request is delayed
    when it waited more than 10 s for the store's rate limit, or took more than 10 s besides:
    Shopify answers a request, or gives up on it with a 504, within 10 s.
    """

    @pytest.mark.parametrize(("orders", "further", "first", "sent", "attempts"), WITHOUT_A_DELAY)
    async def test_a_range_one_fetch_cannot_read_gives_none(
        self, svc, shop, orders_module, monkeypatch, caplog, orders, further, first, sent, attempts
    ):
        caplog.set_level(logging.DEBUG)
        clock = Clock()
        monkeypatch.setattr(orders_module, "monotonic", clock)
        started = clock.now
        fake = shop(orders, further, after_each=taking(clock, *first, then=2.0))

        assert await sales(svc) is None

        assert len(fake.requests) == attempts
        # It stopped because the next request might have ended past the bound, not before.
        spent = clock.now - started
        assert spent - 2.0 + orders_module._REQUEST_SECONDS + orders_module._ANSWER_SECONDS <= 90.0
        assert spent + orders_module._REQUEST_SECONDS + orders_module._ANSWER_SECONDS > 90.0
        assert warnings_of_the_fetch(caplog) == [
            f"fetch_product_sales_data for shop={SHOP} product=42: one fetch cannot read the range in its 90 s: "
            f"the time left does not cover request {sent + 1}, and none of the {sent} before it was delayed; "
            "no total is returned"
        ]
        assert_nothing_of_shopify_logged(caplog)

    @pytest.mark.parametrize(("orders", "further", "first", "sent", "attempts"), AFTER_A_DELAY)
    async def test_running_out_of_time_after_a_delay_raises(
        self, svc, shop, orders_module, monkeypatch, caplog, unavailable, orders, further, first, sent, attempts
    ):
        caplog.set_level(logging.DEBUG)
        clock = Clock()
        monkeypatch.setattr(orders_module, "monotonic", clock)
        fake = shop(orders, further, after_each=taking(clock, *first, then=2.0))

        with pytest.raises(unavailable) as raised:
            await sales(svc)

        assert raised.value.reason == unavailable.OUT_OF_TIME
        assert_a_fixed_reason_and_nothing_else(raised.value, unavailable)
        assert len(fake.requests) == attempts
        assert warnings_of_the_fetch(caplog) == [
            f"fetch_product_sales_data for shop={SHOP} product=42 failed on request {sent + 1}: the time left of "
            "the 90 s a fetch may take does not cover it, and an earlier request was delayed; it was not sent; "
            "the sales may be read later"
        ]
        assert_nothing_of_shopify_logged(caplog)

    async def test_a_rate_limit_wait_longer_than_10_s_is_a_delay(
        self, svc, shop, orders_module, rate_limit, monkeypatch, unavailable
    ):
        """The store was rate limited for 20 s (a 429, a throttled request): not the fetch's own pace (see below)."""
        clock = Clock()
        monkeypatch.setattr(orders_module, "monotonic", clock)
        await rate_limit.rate_limit_tracker.mark_rate_limited(SHOP, 20)
        fake = shop(endless, after_each=taking(clock, then=2.0))

        with pytest.raises(unavailable) as raised:
            await sales(svc)

        assert raised.value.reason == unavailable.OUT_OF_TIME
        assert len(fake.requests) >= 2
        ((waited,), _) = rate_limit.asyncio.sleep.await_args_list[0]
        assert 10.0 < waited <= 20.0  # what RetryableClient waited before the first request

    async def test_a_first_request_the_time_left_does_not_cover_raises(
        self, svc, shop, network, orders_module, monkeypatch, caplog, unavailable
    ):
        """
        Nothing was read, so nothing is known of the range: the time went before the first
        request (the event loop held for 51 s), and may not go the next time.
        """
        caplog.set_level(logging.WARNING, logger=LOGGER)
        readings = [0.0, 51.0]
        monkeypatch.setattr(orders_module, "monotonic", lambda: readings.pop(0) if len(readings) > 1 else readings[0])
        shop([orders_page()])

        with pytest.raises(unavailable) as raised:
            await sales(svc)

        assert raised.value.reason == unavailable.OUT_OF_TIME
        assert network.sent == []
        assert warnings_of_the_fetch(caplog) == [
            f"fetch_product_sales_data for shop={SHOP} product=42 failed on request 1: the time left of the 90 s "
            "a fetch may take does not cover it; it was not sent; the sales may be read later"
        ]

    def test_the_fetch_s_own_pace_is_no_delay(self, orders_module, rate_limit):
        """
        10 s: "Shopify waits up to 10 seconds for a response" (then 504; shopify.dev/docs/api/
        usage/response-codes, 2026-12-14). The longest the fetch's own requests make the next
        one wait for the store's rate limit (rate_limit.graphql_cost_wait_seconds): the requested
        cost of its costliest query, read to err high (graphql_cost.py), out of an empty bucket at
        the slowest restore rate, 100 points a second (Standard; shopify.dev/docs/apps/build/apis/
        graphql-admin/rate-limits, 2026-01): 4.43 s.
        """
        mixin = orders_module.ShopifyOrdersMixin
        search = {"query": "created_at:>='2026-11-01T00:00:00Z' AND created_at:<='2026-11-30T23:59:59Z'", "after": "o1"}
        costs = [
            requested_cost(mixin._ORDERS_QUERY, search),
            requested_cost(mixin._SMALLER_ORDERS_QUERY, search),
            requested_cost(mixin._ORDER_LINE_ITEMS_QUERY, {"id": "gid://shopify/Order/1", "after": "li-100"}),
        ]
        empty_bucket = {"maximumAvailable": 2000.0, "currentlyAvailable": 0.0, "restoreRate": 100.0}
        longest = max(
            rate_limit.graphql_cost_wait_seconds({"requestedQueryCost": cost, "throttleStatus": empty_bucket})
            for cost in costs
        )

        assert longest == pytest.approx(4.43)
        assert orders_module._DELAYED_SECONDS == 10.0
        assert longest < orders_module._DELAYED_SECONDS


# ---------------------------------------------------------------------------
# In real time: a request still running at its deadline is cancelled, and not counted
# ---------------------------------------------------------------------------


class Trickle(httpx.AsyncByteStream):
    """An answer that never ends: a byte at once, then one every 10 ms. httpx's timeouts, per network operation, never fire."""

    def __init__(self):
        self.sent = 0
        self.closed = False

    async def __aiter__(self):
        while True:
            self.sent += 1
            yield b" "
            await asyncio.sleep(0.01)

    async def aclose(self) -> None:
        self.closed = True


@pytest.fixture
def scaled(orders_module, monkeypatch):
    """
    The bound at 1.5 s: each request 0.3 s past its rate-limit wait, 0.2 s for the answer after
    the last; a request that takes more than 0.1 s past its rate-limit wait is delayed.
    """
    monkeypatch.setattr(orders_module, "_REQUEST_SECONDS", 0.3)
    monkeypatch.setattr(orders_module, "_ANSWER_SECONDS", 0.2)
    monkeypatch.setattr(orders_module, "MAX_SALES_FETCH_SECONDS", 1.5)
    monkeypatch.setattr(orders_module, "_DELAYED_SECONDS", 0.1)
    return orders_module


@pytest.fixture
def store_answers(network, monkeypatch):
    """store_answers(handler): what the shop's address answers, in real time (core.safe_fetch._wire_transport)."""
    safe_fetch = importlib.import_module("core.safe_fetch")

    def install(handler) -> None:
        monkeypatch.setattr(safe_fetch, "_wire_transport", lambda verify: httpx.MockTransport(handler))

    return install


class TestInRealTime:
    async def test_an_answer_that_never_ends_is_cut_off_at_the_deadline(
        self, svc, scaled, store_answers, breaker, unavailable, caplog, monkeypatch
    ):
        # A 1 s request deadline (and a 3 s bound) rather than 0.3 s: this test is about an answer
        # that has begun, and on a loaded machine (load 32-75, 2026-12-16) the 0.3 s once ran out
        # before the first byte, in one run of six.
        monkeypatch.setattr(scaled, "_REQUEST_SECONDS", 1.0)
        monkeypatch.setattr(scaled, "MAX_SALES_FETCH_SECONDS", 3.0)
        caplog.set_level(logging.WARNING, logger=LOGGER)
        trickle = Trickle()
        sent = []

        def handler(request):
            sent.append(request)
            return httpx.Response(200, headers={"content-type": "application/json"}, stream=trickle)

        store_answers(handler)
        await breaker.record_failure()  # one failure already: counted on, or reset by a success

        started = time.monotonic()
        with pytest.raises(unavailable) as raised:
            await sales(svc)
        took = time.monotonic() - started

        assert raised.value.reason == unavailable.OUT_OF_TIME
        assert 1.0 <= took < scaled.MAX_SALES_FETCH_SECONDS
        assert len(sent) == 1 and trickle.sent > 0 and trickle.closed
        # Neither a failure of the store nor a success: the fetch's own deadline cut it short.
        assert breaker.get_status()["failure_count"] == 1 and breaker.is_closed
        assert warnings_of_the_fetch(caplog) == [
            f"fetch_product_sales_data for shop={SHOP} product=42 failed on request 1: it was not answered within "
            "the 1 s it was given; it was cancelled; the sales may be read later"
        ]

    async def test_a_fetch_of_slow_pages_ends_within_the_bound(
        self, svc, scaled, store_answers, breaker, unavailable, monkeypatch
    ):
        """
        Each page comes 0.2 s after it is asked for (delayed, at this scale), and every page has
        a next one. (Pages answered without a delay end in None, at the same moment: the time
        check before a request is the same; TestRunningOutOfTime.)
        """
        # A 1 s request deadline and a 3 s bound rather than 0.3 s and 1.5 s, as in the test
        # above: the pages must be answered for the bound to end the fetch. On a loaded machine
        # (load 794, 2026-12-21) the first page missed the 0.3 s deadline, and no page came.
        monkeypatch.setattr(scaled, "_REQUEST_SECONDS", 1.0)
        monkeypatch.setattr(scaled, "MAX_SALES_FETCH_SECONDS", 3.0)
        pages = []

        async def handler(request):
            await asyncio.sleep(0.2)
            pages.append(request)
            return httpx.Response(200, json={"data": endless(len(pages), {})})

        store_answers(handler)

        started = time.monotonic()
        with pytest.raises(unavailable) as raised:
            await sales(svc)
        took = time.monotonic() - started

        assert raised.value.reason == unavailable.OUT_OF_TIME
        assert len(pages) >= 2
        assert took < scaled.MAX_SALES_FETCH_SECONDS


# ---------------------------------------------------------------------------
# The store's circuit breaker counts the fetch's requests as RetryableClient's did
# ---------------------------------------------------------------------------


class TestTheStoresCircuitBreaker:
    async def test_a_failed_request_is_a_failure_of_the_store(self, svc, shop, breaker, unavailable):
        """Each request once, after its retries, as RetryableClient's own breaker counted it."""
        shop([http_status(503)])

        with pytest.raises(unavailable):
            await sales(svc)

        assert breaker.get_status()["failure_count"] == 2  # the page of 250, then the page of 50

    async def test_a_401_is_a_failure_of_the_store_as_before(self, svc, shop, breaker, unavailable):
        """
        As when a 401 gave None (and as RetryableClient's breaker counts it): one failure per
        request, and the store's breaker opens after failure_threshold of them; the fetch after
        that sends nothing.
        """
        fake = shop([UNAUTHORIZED])

        for fetch in range(1, breaker.config.failure_threshold + 1):
            with pytest.raises(unavailable) as raised:
                await sales(svc)
            assert raised.value.reason == unavailable.CREDENTIALS_REFUSED
            assert breaker.get_status()["failure_count"] == fetch == len(fake.requests)

        assert not breaker.is_closed
        with pytest.raises(unavailable) as raised:
            await sales(svc)
        assert raised.value.reason == unavailable.CIRCUIT_OPEN
        assert len(fake.requests) == breaker.config.failure_threshold

    async def test_an_answered_request_is_a_success(self, svc, shop, breaker):
        await breaker.record_failure()
        shop([orders_page()])

        await sales(svc)

        assert breaker.get_status()["failure_count"] == 0

    async def test_the_store_s_breaker_itself_counts_a_cancelled_call(self):
        """Why the client of the fetch has no breaker of its own: CircuitBreaker counts any exception, a cancellation too."""
        circuit_breaker = importlib.import_module("services.integration.circuit_breaker")
        breaker = circuit_breaker.CircuitBreaker("a-store")

        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                async with breaker:
                    await asyncio.sleep(1)

        assert breaker.get_status()["failure_count"] == 1
