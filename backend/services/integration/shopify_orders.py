"""
Shopify Orders Mixin - Orders API for outcome measurement.

Methods:
  - fetch_product_sales_data: Revenue + units for a product over a date range
    (every order of the range; None when that can never be had;
    SalesDataUnavailableError when it cannot be had now but may be later;
    never the total of part of the range; never longer than MAX_SALES_FETCH_SECONDS)

Uses from ShopifyService (via self):
  - _graphql(), _get_shop_domain(), _gid()

Requires: read_orders scope in REQUIRED_SCOPES.
Existing merchants need one-time re-authorization after scope addition.

FIXED (2026-12-11): BUG-484. fetch_product_sales_data returned the total of part of the
range as if it were all of it: it stopped after 20 pages of 50 orders and returned what it
had summed, it read the first 100 line items of each order and no more, and an answer
without an orders list read as a range without sales. It now reads every order created in
the range, 250 a page, and every line item of each (an order with more than 100 is read on
with order(id:) { lineItems(after:) }), or returns None and logs why: a request that
failed, an answer it cannot read, more pages than MAX_ORDER_PAGES or MAX_LINE_ITEM_PAGES, or
TIME_BUDGET_SECONDS spent (since replaced, see below). The two date-times of the range are
parsed, and the search query is written from what was parsed (UTC, whole seconds), so no
text of the caller's reaches Shopify's search syntax. Each request costs a fraction of the
1,000 points Shopify allows one query (see _ORDERS_QUERY).

BUG-484 follow-up (2026-12-15): None for every failure told the caller (the outcome
measurement) that the sales could never be read, and it marked the outcome failed for good
after one 503, one throttled request or one connection reset. A failure that may pass now
raises SalesDataUnavailableError, with a fixed reason; None is kept for what trying again
does not change. And a fetch had no bound: TIME_BUDGET_SECONDS (60 s) was checked before
each request only, while each request could run on for as long as RetryableClient made it
(httpx's timeouts are per network operation). Now no call takes longer than
MAX_SALES_FETCH_SECONDS (90 s), counting every request, retry, pause and rate-limit wait:
see _SalesRequests. A range it cannot read in that time gives None when no request of the
fetch was delayed (_DELAYED_SECONDS): the next fetch would read the same orders at the same
pace, as for more than MAX_ORDER_PAGES pages (raising kept the outcome due for ever, first
in every nightly run: R7-A review). A page of orders Shopify could not answer for 250 is
asked for 50, as its docs advise (_orders_page). The log names what failed in fixed words,
the HTTP status and the GraphQL error codes Shopify documents: never Shopify's text.

R8-H (2026-12-16): an HTTP 401 raises SalesDataUnavailableError (CREDENTIALS_REFUSED); it
gave None, and the outcome was marked failed for good. Since BUG-496 the store's access token
expires and is refreshed, and a merchant can reconnect the store: the store may take the app's
credentials at a later try. And a page asked again for 50 counts as a fifth of a page toward
MAX_ORDER_PAGES, not as a whole one (R7-A review).

Place at: backend/services/integration/shopify_orders.py
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from time import monotonic

import httpx

from .circuit_breaker import CircuitOpenError
from .http_client import RetryableClient
from .rate_limit import MAX_WAIT_SECONDS, rate_limit_tracker
from .retry import RetryConfig

logger = logging.getLogger(__name__)


class SalesDataUnavailableError(Exception):
    """
    The product's sales of the range cannot be read now, and may be later: Shopify could not
    answer (an HTTP 5xx or 408 after the retries, INTERNAL_SERVER_ERROR), it is rate limiting
    the app (429, THROTTLED), the request failed on the way (any httpx.RequestError), the
    store's circuit breaker is open, the fetch ran out of MAX_SALES_FETCH_SECONDS after a
    request of it was delayed (see _DELAYED_SECONDS), or the store refused the app's
    credentials (HTTP 401: an expired token, which is refreshed, or a store the merchant can
    reconnect). The table in _failure gives the reason for each.
    fetch_product_sales_data raises it where it returns None for what trying again does not
    change: a caller keeps the work that needs the sales for a later try.

    woocommerce_orders.py raises it for a WooCommerce store by the same rule (STORE_ERROR instead
    of SHOPIFY_ERROR). The measurement task raises it too, before a fetch: TOKEN_UNUSABLE (the token could not be
    refreshed or decrypted) and NOT_CONNECTED (the integration is paused or disconnected), which
    the token's next refresh or the merchant can change.

    `reason`, also the message, is one of the fixed texts below: never the store's text, the
    store's URL or the access token. It is raised on its own, without the exception it was
    raised for (no __cause__, no __context__), whose text could carry them.
    """

    RATE_LIMITED = "the store is rate limiting this app's requests"
    SHOPIFY_ERROR = "Shopify could not answer the request"
    STORE_ERROR = "the store could not answer the request"
    CONNECTION_FAILED = "the request to the store failed on the way"
    CIRCUIT_OPEN = "the store's circuit breaker is open; nothing was sent"
    OUT_OF_TIME = "the fetch ran out of time"
    CREDENTIALS_REFUSED = "the store refused the app's credentials"
    TOKEN_UNUSABLE = "the store's access token cannot be used now"
    NOT_CONNECTED = "the store is not connected"

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------------------
# The time one fetch may take
# ---------------------------------------------------------------------------
#
# The caller (workers/tasks/outcome_measurement_tasks.py) measures one outcome after another
# in a Celery run limited to 270 s (CELERY_TASK_SOFT_TIME_LIMIT; 300 s hard), with up to two
# fetches per outcome: with MAX_SALES_FETCH_SECONDS it can start a fetch only when the run
# has that time left.
# RetryableClient alone bounds nothing: httpx's timeout applies to each network operation
# (connecting, each read, each write), not to a request, so a store that sends its answer a
# few bytes at a time is never timed out; retries and the rate-limit wait come on top.
# Each request of the fetch is given a deadline instead (_SalesRequests).

# One retry, not RetryableClient's default three, and 15 s per network operation, not 30:
# more than the 10 s Shopify waits for a query before it answers 504 itself ("Shopify waits
# up to 10 seconds for a response": shopify.dev/docs/api/usage/response-codes), so a page
# too slow for Shopify comes back as its 504, which a smaller page may avoid (_orders_page).
SALES_FETCH_RETRY_CONFIG = RetryConfig(max_retries=1, base_delay=1.0, max_delay=5.0)
SALES_FETCH_TIMEOUT_SECONDS = 15.0


def _request_seconds(config: RetryConfig, timeout: float) -> float:
    """
    The time one request of the fetch is given after its rate-limit wait: a `timeout` for
    each of its attempts (config.max_retries + 1), and config.max_delay for each pause
    between them (retry.calculate_backoff_delay never pauses longer).
    """
    return (config.max_retries + 1) * timeout + config.max_retries * config.max_delay


_REQUEST_SECONDS = _request_seconds(SALES_FETCH_RETRY_CONFIG, SALES_FETCH_TIMEOUT_SECONDS)  # 35 s

# After the last request: reading its answer, adding it up and logging; for a request cut
# short at its deadline, closing its connection. The largest page (250 orders of 100 line
# items) takes a fraction of a second.
_ANSWER_SECONDS = 5.0

# How long after it started a fetch still sends a request that has to wait the longest a
# request waits for the store's rate limit (rate_limit.MAX_WAIT_SECONDS); one that waits
# less, for longer. Its first request is always sent.
_START_SECONDS = 20.0

# The longest one fetch_product_sales_data call takes: 90 s, every request, retry, pause,
# rate-limit wait and the request in flight counted. Before each request, the time left
# must cover its rate-limit wait, _REQUEST_SECONDS and _ANSWER_SECONDS, or it is not sent;
# a request still running at its deadline is cancelled, and the fetch raises
# SalesDataUnavailableError (OUT_OF_TIME). A request not sent ends it the same way after a
# delayed request (_DELAYED_SECONDS), or when it is the first. After requests none of which
# was delayed, the time went to reading the range, and the next fetch would read the same
# orders at the same pace: the range is more than one fetch reads, and the fetch returns
# None, as for more than MAX_ORDER_PAGES pages.
MAX_SALES_FETCH_SECONDS = _START_SECONDS + MAX_WAIT_SECONDS + _REQUEST_SECONDS + _ANSWER_SECONDS

# A request of the fetch is delayed when it waited longer than this for the store's rate
# limit, or took longer than this besides: Shopify answers a request, or gives up on it with a
# 504, within 10 s ("Shopify waits up to 10 seconds for a response":
# shopify.dev/docs/api/usage/response-codes), and the fetch's own requests never make the next
# one wait that long (4.43 s at most: its costliest query, 443 points read to err high, out of
# an empty bucket at the slowest restore rate, 100 points a second). So a delay is a slow
# attempt and its retry, an answer slower than Shopify gives, a request cut short, or a longer
# rate-limit wait than the fetch's own pace makes (after a 429 or a throttled request, or with
# limits Shopify lowered under load): time that may not be lost the next time. A quick 5xx and
# its retry, or a page asked again for 50 after quick ones, cost the fetch a second or two: no
# delay.
_DELAYED_SECONDS = 10.0

# The codes of Shopify's GraphQL errors that say the request may go through later
# (shopify.dev/docs/api/admin-graphql/2026-01, "Status and error codes"): THROTTLED, "The
# client has exceeded the rate limit. Similar to 429 Too Many Requests.", and
# INTERNAL_SERVER_ERROR, "returned instead of 500 Internal Server Error in most
# circumstances". Not ACCESS_DENIED ("Similar to 401 Unauthorized"), SHOP_INACTIVE ("The
# shop is not active"), MAX_COST_EXCEEDED (the query asks for more than one query may: the
# same query always does), nor a code that page does not list.
_TRANSIENT_ERROR_CODES = frozenset({"THROTTLED", "INTERNAL_SERVER_ERROR"})
_INTERNAL_SERVER_ERROR = "INTERNAL_SERVER_ERROR"

# The codes a log line names: those the same page documents. Any other is "an undocumented
# code": the codes are text of Shopify's answer.
_DOCUMENTED_ERROR_CODES = frozenset(
    {"THROTTLED", "ACCESS_DENIED", "SHOP_INACTIVE", "INTERNAL_SERVER_ERROR", "MAX_COST_EXCEEDED"}
)


class _OutOfTimeError(Exception):
    """
    The time left of MAX_SALES_FETCH_SECONDS does not cover the next request, after a delayed
    one (`after_a_delay`) or before the first: it was not sent.
    """

    def __init__(self, after_a_delay: bool) -> None:
        super().__init__(after_a_delay)
        self.after_a_delay = after_a_delay


class _CutShortError(Exception):
    """A request still running at its deadline, `seconds` after it began, was cancelled."""

    def __init__(self, seconds: float) -> None:
        super().__init__(seconds)
        self.seconds = seconds


class _NoTotalError(Exception):
    """The complete total of the range cannot be had; the message says why (it is logged)."""


# The orders a page of the range asks for, and those of a page asked again when Shopify could
# not answer for that many (ShopifyOrdersMixin._orders_page): orders(first: 250) and
# orders(first: 50) in its queries.
_PAGE_ORDERS = 250
_SMALLER_PAGE_ORDERS = 50


class ShopifyOrdersMixin:
    """Orders API access for ShopifyService."""

    # The most pages of 250 orders one fetch reads: 10,000 orders created in the range. A page
    # asked again for 50 counts as the fifth of a page it is (R8-H; it counted as a whole page,
    # so a range that needed such pages reached the cap with fewer orders: R7-A review). A
    # store with more orders in the range gets None, not the total of its first 10,000 (it got
    # the total of its first 1,000 before BUG-484, without a word); so does a range one fetch
    # cannot read in MAX_SALES_FETCH_SECONDS without a delay, which at 2 s a page is about 25
    # pages. Shopify pages no deeper than 25,000 objects into a list anyway
    # (shopify.dev/docs/api/usage/pagination-graphql, "Pagination limits").
    MAX_ORDER_PAGES = 40

    # The most requests one fetch makes for the line items of orders with more than the 100
    # read with the order: 250 more line items each.
    MAX_LINE_ITEM_PAGES = 40

    # How long one fetch may take: MAX_SALES_FETCH_SECONDS (module level). It replaces
    # TIME_BUDGET_SECONDS (60 s), which was checked before each request only.

    # One line item, as both queries read it: the product it sold, how many, and its total
    # before discounts in the shop's currency.
    _LINE_ITEM_FIELDS = """
        fragment SalesLineItem on LineItem {
            quantity
            product { id }
            originalTotalSet { shopMoney { amount } }
        }
    """

    # The orders created in the range, oldest first, each with its first 100 line items.
    #
    # Requested cost (Shopify refuses a query whose requested cost is over 1,000 points before
    # it runs it: shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits, "Single query
    # limit"): 233 points on 2026-01, the version that answers this app's 2025-10 requests,
    # as Shopify's cost calculator answered on 2026-12-11; 443 by the published rules read so
    # that every guess errs high (tests/integration_security/graphql_cost.py). A connection
    # costs 2 + max(1, floor(2 ln first)) x its node, not 2 + first x its node: the same page's
    # example "Order export" (250 orders with 100 line items each) costs 376.
    #
    # sortKey CREATED_AT: the field searched, as Shopify advises for a range search
    # (pagination-graphql, "Search performance considerations"), and one that no update
    # changes, so a scan reads each order once.
    _ORDERS_QUERY = (
        _LINE_ITEM_FIELDS
        + """
        query FetchOrdersForProduct($query: String!, $after: String) {
            orders(first: 250, sortKey: CREATED_AT, query: $query, after: $after) {
                edges {
                    node {
                        id
                        createdAt
                        lineItems(first: 100) {
                            edges { node { ...SalesLineItem } }
                            pageInfo { hasNextPage endCursor }
                        }
                    }
                }
                pageInfo { hasNextPage endCursor }
            }
        }
    """
    )

    # The same query for 50 orders: sent once for a page Shopify could not answer for 250
    # (see _orders_page). Requested cost: 283 by the rules read to err high.
    _SMALLER_ORDERS_QUERY = _ORDERS_QUERY.replace("orders(first: 250,", "orders(first: 50,")

    # The line items of one order after the first 100. Requested cost: 25 points on 2026-01
    # (asked as above), 48 by the rules read to err high.
    _ORDER_LINE_ITEMS_QUERY = (
        _LINE_ITEM_FIELDS
        + """
        query FetchOrderLineItems($id: ID!, $after: String) {
            order(id: $id) {
                lineItems(first: 250, after: $after) {
                    edges { node { ...SalesLineItem } }
                    pageInfo { hasNextPage endCursor }
                }
            }
        }
    """
    )

    async def fetch_product_sales_data(
        self,
        store_url: str,
        access_token: str,
        external_product_id: str,
        created_at_min: str,
        created_at_max: str,
    ) -> dict | None:
        """
        Fetch revenue and units sold for a specific product over a date range.

        Reads every order created in the range (orders query, created_at search) and sums
        the line items of the product: their quantity, and their total before discounts in
        the shop's currency (originalTotalSet.shopMoney), as Decimal.

        Args:
            store_url: Shopify store URL
            access_token: Decrypted access token
            external_product_id: Numeric Shopify product ID
            created_at_min: ISO 8601 date-time (inclusive)
            created_at_max: ISO 8601 date-time (inclusive)
            Both are read to the whole second (a fraction is dropped), as Shopify returns an
            order's createdAt; one without an offset is UTC, a date alone its midnight. So a
            range that ends at T - 1 s and one that starts at T share no order and miss none
            (a whole-second <= bound takes in the whole of that second).

        Returns:
            {"revenue": Decimal, "units": int} for every order created in the range, or None
            when that can never be had: a range that is not two date-times in order, an
            answer that cannot be read, an answer that says the request will not go through
            (an HTTP status other than 401, 408, 429 and 5xx; GraphQL errors other than
            THROTTLED and INTERNAL_SERVER_ERROR, or one without a code), a shop address that is
            refused, more than MAX_ORDER_PAGES pages of 250 orders or MAX_LINE_ITEM_PAGES pages
            of line items, more than one fetch reads in MAX_SALES_FETCH_SECONDS when no request
            of it was delayed (_DELAYED_SECONDS). Never the total of part of the range. Each
            None is logged with the reason.

        Raises:
            SalesDataUnavailableError: the total cannot be had now, and may be later, an HTTP
            401 included (see there, and the table in _failure). Logged with what failed.

        Takes no longer than MAX_SALES_FETCH_SECONDS.

        Requires: read_orders scope.
        """
        started = monotonic()
        shop_domain = self._get_shop_domain(store_url)
        start, end = _instant(created_at_min), _instant(created_at_max)
        if start is None or end is None or start > end:
            logger.warning(
                "fetch_product_sales_data for shop=%s product=%s: the range is not two ISO 8601 "
                "date-times, the first not after the second; nothing was sent",
                shop_domain,
                external_product_id,
            )
            return None

        sales = _Sales(self._gid("Product", external_product_id), external_product_id, start, end)
        failure: tuple[str | None, str] | None = None
        try:
            # No circuit breaker of the client's own: _SalesRequests puts the store's around
            # each request, and does not count one it cuts short.
            async with RetryableClient(
                store_url, "shopify", SALES_FETCH_RETRY_CONFIG, SALES_FETCH_TIMEOUT_SECONDS, use_circuit_breaker=False
            ) as client:
                requests = _SalesRequests(client, store_url, started)
                await self._read_sales(requests, shop_domain, access_token, sales)
        except _NoTotalError as stop:
            logger.warning(
                "fetch_product_sales_data for shop=%s product=%s: %s; no total is returned",
                shop_domain,
                external_product_id,
                stop,
            )
            return None
        except (
            _OutOfTimeError,
            _CutShortError,
            CircuitOpenError,
            httpx.HTTPStatusError,
            httpx.RequestError,
            ValueError,
        ) as exc:
            failure = _failure(exc)

        if failure is not None:
            # Out of the except clause: the error raised below comes without the one caught.
            unavailable, what = failure
            logger.warning(
                "fetch_product_sales_data for shop=%s product=%s failed on request %d: %s; %s",
                shop_domain,
                external_product_id,
                sales.requests,
                what,
                "no total is returned" if unavailable is None else "the sales may be read later",
            )
            if unavailable is None:
                return None
            raise SalesDataUnavailableError(unavailable)

        if sales.outside_range:
            # Shopify ignores a search it cannot read and returns every order: they were not counted.
            logger.warning(
                "fetch_product_sales_data for shop=%s product=%s: Shopify returned %d orders created "
                "outside the range; they were not counted",
                shop_domain,
                external_product_id,
                sales.outside_range,
            )
        return {"revenue": sales.revenue, "units": sales.units}

    async def _read_sales(
        self, requests: "_SalesRequests", shop_domain: str, access_token: str, sales: "_Sales"
    ) -> None:
        """Every page of orders of the range into `sales`, and every line item of each order."""
        variables: dict = {"query": sales.search_query}
        while True:  # each page adds 50 or 250 to sales.orders_asked_for, which the cap below bounds
            data = await self._orders_page(requests, shop_domain, access_token, sales, variables)
            orders, after = _connection(data.get("orders"), "orders")
            for order in orders:
                more = sales.add_order(order)
                while more is not None:
                    if sales.line_item_pages >= self.MAX_LINE_ITEM_PAGES:
                        raise _NoTotalError(
                            f"the orders of the range have more than {self.MAX_LINE_ITEM_PAGES} further pages "
                            "of line items"
                        )
                    sales.requests += 1
                    sales.line_item_pages += 1
                    order_id, line_items_after = more
                    data = await self._graphql(
                        requests,
                        shop_domain,
                        access_token,
                        self._ORDER_LINE_ITEMS_QUERY,
                        {"id": order_id, "after": line_items_after},
                    )
                    more = sales.add_order_line_items(order_id, data.get("order"))
            if after is None:
                return
            if sales.orders_asked_for >= self.MAX_ORDER_PAGES * _PAGE_ORDERS:
                raise _NoTotalError(f"the range has more than {self.MAX_ORDER_PAGES} pages of {_PAGE_ORDERS} orders")
            variables = {"query": sales.search_query, "after": after}

    async def _orders_page(
        self, requests: "_SalesRequests", shop_domain: str, access_token: str, sales: "_Sales", variables: dict
    ) -> dict:
        """
        One page of the orders of the range: 250 orders, or 50 from the same cursor when
        Shopify could not answer for 250 (an HTTP 5xx after the retries, or GraphQL errors all
        INTERNAL_SERVER_ERROR), as its docs advise: "a large page of objects that each have
        many related records can return an INTERNAL_SERVER_ERROR error or a 5xx status code.
        If this happens, then request fewer objects per page" (shopify.dev/docs/apps/build/
        apis/graphql-admin/rate-limits, "Single query limit"). Asked once; the next page is
        asked for 250 again. What the second answer is decides. The page returned adds the
        number of orders it asked for, 250 or 50, to sales.orders_asked_for (MAX_ORDER_PAGES).
        """
        sales.requests += 1
        try:
            data = await self._graphql(requests, shop_domain, access_token, self._ORDERS_QUERY, variables)
        except (httpx.HTTPStatusError, ValueError) as exc:
            if not _fewer_orders_may_do(exc):
                raise
            logger.info(
                "fetch_product_sales_data for shop=%s product=%s: Shopify could not answer request %d (%s) "
                "for 250 orders; asking for 50, from the same cursor",
                shop_domain,
                sales.product_id,
                sales.requests,
                _failure(exc)[1],
            )
        else:
            sales.orders_asked_for += _PAGE_ORDERS
            return data
        sales.requests += 1
        data = await self._graphql(requests, shop_domain, access_token, self._SMALLER_ORDERS_QUERY, variables)
        sales.orders_asked_for += _SMALLER_PAGE_ORDERS
        return data


class _Sales:
    """The product's sales in the orders of a range, summed as they are read."""

    def __init__(self, product_gid: str, product_id: str, start: datetime, end: datetime) -> None:
        self.product_gid = product_gid
        self.product_id = product_id  # the caller's (numeric) id, for the log
        self.start = start
        self.end = end
        # Written from the parsed date-times only: digits, "-", ":", "T" and "Z" between the quotes.
        self.search_query = f"created_at:>='{_search_time(start)}' AND created_at:<='{_search_time(end)}'"
        self.revenue = Decimal("0")
        self.units = 0
        self.requests = 0  # requests sent (or about to be)
        self.line_item_pages = 0  # of them, requests for the further line items of an order
        self.orders_asked_for = 0  # by the pages of orders answered: 250 a page, 50 a page asked again
        self.outside_range = 0  # orders Shopify returned that were not created in the range

    def add_order(self, order: dict) -> tuple[str, str] | None:
        """
        One order of a page: its line items added when it was created in the range, and
        (its id, the cursor to read on from) when it has more line items than came with it.
        """
        order_id = order.get("id")
        if not isinstance(order_id, str) or not order_id:
            raise _NoTotalError("Shopify's answer has an order without an id")
        created_at = _instant(order.get("createdAt"))
        if created_at is None:
            # Not the order's id: it is text of Shopify's answer (see _failure).
            raise _NoTotalError("Shopify's answer has no creation time for an order")
        line_items, after = _connection(order.get("lineItems"), "line items")
        if not self.start <= created_at <= self.end:
            self.outside_range += 1
            return None
        self._add_line_items(line_items)
        return None if after is None else (order_id, after)

    def add_order_line_items(self, order_id: str, order: object) -> tuple[str, str] | None:
        """The answer for an order's further line items: added; (id, cursor) while it has more."""
        if not isinstance(order, dict):
            raise _NoTotalError("Shopify's answer has no order to read further line items from")
        line_items, after = _connection(order.get("lineItems"), "line items")
        self._add_line_items(line_items)
        return None if after is None else (order_id, after)

    def _add_line_items(self, line_items: list[dict]) -> None:
        for item in line_items:
            if "product" not in item:
                raise _NoTotalError("Shopify's answer has a line item without its product")
            product = item["product"]
            if product is None:
                continue  # a custom item, or its product was deleted: no product's sale
            product_id = product.get("id") if isinstance(product, dict) else None
            if not isinstance(product_id, str):
                raise _NoTotalError("Shopify's answer has a line item whose product has no id")
            if product_id != self.product_gid:
                continue
            quantity = item.get("quantity")
            if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 0:
                raise _NoTotalError("Shopify's answer has a line item of the product without a quantity")
            amount = _amount(item)
            if amount is None:
                raise _NoTotalError("Shopify's answer has a line item of the product without an amount")
            self.units += quantity
            self.revenue += amount


def _connection(connection: object, name: str) -> tuple[list[dict], str | None]:
    """
    The nodes of a connection in an answer ({edges: [{node}], pageInfo: {hasNextPage,
    endCursor}}), and the cursor of its next page (None on the last). _NoTotalError for one that
    cannot be read: Shopify's schema makes each of these non-null, so it is no empty list.
    """
    edges = connection.get("edges") if isinstance(connection, dict) else None
    page_info = connection.get("pageInfo") if isinstance(connection, dict) else None
    has_next_page = page_info.get("hasNextPage") if isinstance(page_info, dict) else None
    if not isinstance(edges, list) or not isinstance(has_next_page, bool):
        raise _NoTotalError(f"Shopify's answer has no list of {name} that can be read")
    nodes = [edge.get("node") if isinstance(edge, dict) else None for edge in edges]
    if not all(isinstance(node, dict) for node in nodes):
        raise _NoTotalError(f"Shopify's answer has a list of {name} that cannot be read")
    if not has_next_page:
        return nodes, None
    end_cursor = page_info.get("endCursor")
    if not isinstance(end_cursor, str) or not end_cursor:
        raise _NoTotalError(f"Shopify reported more {name} but no cursor to continue from")
    return nodes, end_cursor


def _instant(value: object) -> datetime | None:
    """
    An ISO 8601 date-time as an aware datetime in UTC, to the whole second (a fraction is
    dropped); without an offset it is UTC, a date alone is its midnight. None if it is not one.
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).replace(microsecond=0)
    except (ValueError, OverflowError):
        return None


def _search_time(instant: datetime) -> str:
    """A UTC datetime as Shopify's search syntax takes it: 2026-11-01T00:00:00Z."""
    return instant.replace(tzinfo=None).isoformat(timespec="seconds") + "Z"


def _amount(line_item: dict) -> Decimal | None:
    """originalTotalSet.shopMoney.amount (a Decimal sent as a string) as a finite Decimal; None if it is not one."""
    total = line_item.get("originalTotalSet")
    shop_money = total.get("shopMoney") if isinstance(total, dict) else None
    amount = shop_money.get("amount") if isinstance(shop_money, dict) else None
    if not isinstance(amount, str):
        return None
    try:
        value = Decimal(amount)
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


class _SalesRequests:
    """
    What the fetch sends its requests through (ShopifyService._graphql() calls post(),
    woocommerce_orders.py get()):
    RetryableClient, within MAX_SALES_FETCH_SECONDS, behind the store's circuit breaker.

    Before each request, the time left must cover the longest the request may take: the
    rate-limit wait RetryableClient makes first (_rate_limit_wait), then _REQUEST_SECONDS,
    then _ANSWER_SECONDS for its answer. If it does not, nothing is sent: _OutOfTimeError
    when a request of the fetch was delayed (`delayed`, see _DELAYED_SECONDS) or none was
    sent yet, _NoTotalError when requests were sent and none was delayed. A request still
    running at its deadline (the wait and _REQUEST_SECONDS after it began) is cancelled
    (_CutShortError).

    The store's circuit breaker is put around each request as RetryableClient puts it
    (http_client._RefusalsAreNotFailures), with one more exception: a request cut short at
    its deadline is neither a failure nor a success of the store (_CountedByTheStoresBreaker).
    RetryableClient's own breaker counts any exception, a cancellation too, so the fetch's
    client has none: the store's syncs and price pushes go through the same breaker.

    `store_url` is the key of the store's state in the rate-limit tracker, which _graphql()
    updates from each answer's cost (ShopifyService._rate_limit_key), as RetryableClient's.
    """

    def __init__(self, client: RetryableClient, store_url: str, started: float) -> None:
        self._client = client
        self.store_url = store_url
        self._started = started
        self.sent = 0  # requests sent (or refused on the way)
        self.delayed = False  # a request waited, or took besides, more than _DELAYED_SECONDS

    async def post(self, url: str, **kwargs) -> httpx.Response:
        return await self._send(self._client.post, url, **kwargs)

    async def get(self, url: str, **kwargs) -> httpx.Response:
        return await self._send(self._client.get, url, **kwargs)

    async def _send(self, request: Callable[..., Awaitable[httpx.Response]], url: str, **kwargs) -> httpx.Response:
        # Imported here, not with RetryableClient above: tests/test_shopify_service.py imports
        # this module on stand-ins of http_client and circuit_breaker that define only the
        # names imported there (as ShopifyService._token_request imports for the same reason).
        from .circuit_breaker import circuit_breaker_registry

        breaker = await circuit_breaker_registry.get(self.store_url)
        wait = await _rate_limit_wait(self.store_url)
        seconds = wait + _REQUEST_SECONDS
        began = monotonic()
        if began - self._started + seconds + _ANSWER_SECONDS > MAX_SALES_FETCH_SECONDS:
            if self.delayed or not self.sent:  # before the first request, nothing is known of the range
                raise _OutOfTimeError(self.delayed)
            raise _NoTotalError(
                f"one fetch cannot read the range in its {MAX_SALES_FETCH_SECONDS:g} s: the time left does not "
                f"cover request {self.sent + 1}, and none of the {self.sent} before it was delayed"
            )
        self.sent += 1
        try:
            async with _CountedByTheStoresBreaker(breaker):
                try:
                    async with asyncio.timeout(seconds) as deadline:
                        return await request(url, **kwargs)
                except TimeoutError:
                    if deadline.expired():
                        raise _CutShortError(seconds) from None
                    raise
        finally:
            # Answered, failed or cut short: a request that took this long lost the fetch time
            # it may not lose the next time.
            if wait > _DELAYED_SECONDS or monotonic() - began - wait > _DELAYED_SECONDS:
                self.delayed = True


class _CountedByTheStoresBreaker:
    """
    The store's circuit breaker around one request: CircuitOpenError while it is open, and
    the request counted as a success or a failure of the store when it ends, except a request
    refused for its address (StoreUrlNotAllowedError: nothing was sent, as in RetryableClient)
    and one the fetch cut short at its deadline (_CutShortError: the store may have been on
    its way to answer). CircuitBreaker itself counts every exception, CancelledError too
    (CircuitBreakerConfig.excluded_exceptions is empty).
    """

    def __init__(self, breaker) -> None:
        self._breaker = breaker

    async def __aenter__(self) -> None:
        await self._breaker.__aenter__()

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """Never suppresses the request's exception (CircuitBreaker.__aexit__ does not either)."""
        from .http_client import StoreUrlNotAllowedError  # see _SalesRequests._send

        if exc_type is not None and issubclass(exc_type, (StoreUrlNotAllowedError, _CutShortError)):
            return
        await self._breaker.__aexit__(exc_type, exc_val, exc_tb)


async def _rate_limit_wait(store_url: str) -> float:
    """
    How long RetryableClient will wait for the store's rate limit before it sends the next
    request (rate_limit_tracker.wait_if_needed): as long as the store is still limited for,
    0.0 when it is not, and 0.0 when that is more than MAX_WAIT_SECONDS (it does not wait).
    """
    state = await rate_limit_tracker.get_state(store_url)
    if not state.should_wait():
        return 0.0
    wait = state.get_wait_time()
    return 0.0 if wait > MAX_WAIT_SECONDS else wait


def _fewer_orders_may_do(exc: Exception) -> bool:
    """Shopify could not answer for a page of orders: an HTTP 5xx, or GraphQL errors that are all INTERNAL_SERVER_ERROR."""
    from .shopify_service import ShopifyGraphQLError  # it imports this module

    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return (
        isinstance(exc, ShopifyGraphQLError)
        and not exc.has_codeless_error
        and set(exc.codes) == {_INTERNAL_SERVER_ERROR}
    )


def _failure(exc: Exception) -> tuple[str | None, str]:
    """
    How a request of the fetch failed: the reason of the SalesDataUnavailableError to raise
    when the sales may be read later, None when trying again would not change it; and what
    failed, in words for the log. Both are fixed texts, with an HTTP status, a class name or a
    GraphQL error code Shopify documents: never what Shopify's answer or the exception says
    (its messages, an order's id), the URL or the access token.

        What failed                                               Raises (reason), or None
        --------------------------------------------------------  ------------------------
        HTTP 401                                                  CREDENTIALS_REFUSED
        HTTP 408 (decided: retried, as a 5xx is)                  SHOPIFY_ERROR
        HTTP 429                                                  RATE_LIMITED
        HTTP 5xx, after the retries                               SHOPIFY_ERROR
        any other HTTP status (3xx, 400, 402-404, 423, ...)       None
        any httpx.RequestError                                    CONNECTION_FAILED
        THROTTLED, with or without other codes                    RATE_LIMITED
        GraphQL errors all INTERNAL_SERVER_ERROR                  SHOPIFY_ERROR
        any other GraphQL errors (ACCESS_DENIED, SHOP_INACTIVE,   None
          MAX_COST_EXCEEDED, an undocumented code), or one
          without a code
        the store's circuit breaker open                          CIRCUIT_OPEN
        the time run out after a delayed request, or before the   OUT_OF_TIME
          first; a request cut short at its deadline
        an answer that cannot be read, a refused shop address,    None
          any other ValueError

    Not now: an HTTP 5xx (after the retries): "Most are transient, so retry the request"
    (shopify.dev/docs/api/usage/response-codes, "Server error codes"); 408 and 429, which
    RetryableClient retries too (408 is decided, R8-H: it raises with the 5xx it is retried
    with, not None with the other 4xx); 401: "An expired access token also returns this
    status" (the same page, 2026-12-16), and since BUG-496 the token expires and is refreshed,
    and a merchant can reconnect the store. Only the status 401: a missing scope is ACCESS_DENIED
    in an answer of 200 (the same page, "403 Forbidden"), which stays None; and the 401 is not
    retried (RetryConfig.retry_status_codes), nor asked again for 50 (_fewer_orders_may_do),
    and the store's circuit breaker counts it as a failure, as it did when it gave None. Any
    httpx.RequestError (a connection error, a timeout, an answer that broke the protocol or that
    the transport refused unread); THROTTLED (_graphql() raises ShopifyThrottledError whenever
    it is among the codes), or errors that are all INTERNAL_SERVER_ERROR
    (_TRANSIENT_ERROR_CODES); the store's circuit breaker open (it closes again after its
    timeout); the time run out after a delayed request, or a request cut short (time run out
    without a delay is no failure of a request: _SalesRequests._send ends the fetch with None, a
    range more than one fetch reads).
    """
    # Imported here: shopify_service imports this module (and see _SalesRequests._send).
    from .http_client import StoreUrlNotAllowedError
    from .shopify_service import (
        GRAPHQL_ANSWER_NOT_AN_OBJECT,
        GRAPHQL_DATA_NOT_AN_OBJECT,
        GRAPHQL_ERRORS_UNREADABLE,
        GRAPHQL_NO_DATA,
        ShopifyGraphQLError,
        ShopifyThrottledError,
    )

    unavailable = SalesDataUnavailableError
    if isinstance(exc, _OutOfTimeError):
        delayed = ", and an earlier request was delayed" if exc.after_a_delay else ""
        return (
            unavailable.OUT_OF_TIME,
            f"the time left of the {MAX_SALES_FETCH_SECONDS:g} s a fetch may take does not cover it{delayed}; "
            "it was not sent",
        )
    if isinstance(exc, _CutShortError):
        return (
            unavailable.OUT_OF_TIME,
            f"it was not answered within the {exc.seconds:g} s it was given; it was cancelled",
        )
    if isinstance(exc, CircuitOpenError):
        return unavailable.CIRCUIT_OPEN, "the store's circuit breaker is open; nothing was sent"
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        what = f"Shopify answered HTTP {status}"
        if status == 401:
            return unavailable.CREDENTIALS_REFUSED, what
        if status == 429:
            return unavailable.RATE_LIMITED, what
        if status == 408 or status >= 500:
            return unavailable.SHOPIFY_ERROR, what
        return None, what
    if isinstance(exc, httpx.RequestError):
        # The class says what failed; its text is left out (it may be the remote's).
        return unavailable.CONNECTION_FAILED, f"the request to Shopify failed ({type(exc).__name__})"
    if isinstance(exc, ShopifyGraphQLError):
        if str(exc) == GRAPHQL_ERRORS_UNREADABLE:  # a fixed text of _graphql()'s
            what = GRAPHQL_ERRORS_UNREADABLE
        else:
            what = f"Shopify answered with GraphQL errors: {documented_error_codes(exc)}"
        if isinstance(exc, ShopifyThrottledError):
            return unavailable.RATE_LIMITED, what
        if exc.codes and not exc.has_codeless_error and set(exc.codes) <= _TRANSIENT_ERROR_CODES:
            return unavailable.SHOPIFY_ERROR, what
        return None, what
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):  # from response.json() in _graphql
        return None, "Shopify's answer is not JSON"
    if isinstance(exc, StoreUrlNotAllowedError):
        return None, "the shop's address was refused (StoreUrlNotAllowedError); nothing was sent"
    text = str(exc)
    # An answer _graphql() cannot read: its message is one of its fixed texts.
    if text in (GRAPHQL_ANSWER_NOT_AN_OBJECT, GRAPHQL_DATA_NOT_AN_OBJECT, GRAPHQL_NO_DATA):
        return None, text
    return None, f"the request failed ({type(exc).__name__})"


def documented_error_codes(exc) -> str:
    """A ShopifyGraphQLError's codes for the log: each documented one by name, each once; never another code's text."""
    names = [code if code in _DOCUMENTED_ERROR_CODES else "an undocumented code" for code in exc.codes]
    if exc.has_codeless_error:
        names.append("an error without a code")
    return ", ".join(dict.fromkeys(names)) or "no code"
