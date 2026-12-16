"""
Shopify Orders Mixin - Orders API for outcome measurement.

Methods:
  - fetch_product_sales_data: Revenue + units for a product over a date range
    (every order of the range, or None: never the total of part of it)

Uses from ShopifyService (via self):
  - _graphql(), _get_shop_domain(), _gid()
  - retry_config

Requires: read_orders scope in REQUIRED_SCOPES.
Existing merchants need one-time re-authorization after scope addition.

FIXED (2026-12-11): BUG-484. fetch_product_sales_data returned the total of part of the
range as if it were all of it: it stopped after 20 pages of 50 orders and returned what it
had summed, it read the first 100 line items of each order and no more, and an answer
without an orders list read as a range without sales. It now reads every order created in
the range, 250 a page, and every line item of each (an order with more than 100 is read on
with order(id:) { lineItems(after:) }), or returns None and logs why: a request that
failed, an answer it cannot read, more pages than MAX_ORDER_PAGES or MAX_LINE_ITEM_PAGES, or
TIME_BUDGET_SECONDS spent. The two date-times of the range are parsed, and the search query
is written from what was parsed (UTC, whole seconds), so no text of the caller's reaches
Shopify's search syntax. Each request costs a fraction of the 1,000 points Shopify allows
one query (see _ORDERS_QUERY).

Place at: backend/services/integration/shopify_orders.py
"""

import json
import logging
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from time import monotonic

import httpx

from .circuit_breaker import CircuitOpenError
from .http_client import RetryableClient
from .shopify_products import _remote_text

logger = logging.getLogger(__name__)


class _NoTotalError(Exception):
    """The complete total of the range cannot be had; the message says why (it is logged)."""


class ShopifyOrdersMixin:
    """Orders API access for ShopifyService."""

    # The most pages of orders one fetch reads: 10,000 orders created in the range, 250 a
    # page. A store with more orders in the range gets None, not the total of its first
    # 10,000 (it got the total of its first 1,000 before BUG-484, without a word). Shopify
    # pages no deeper than 25,000 objects into a list anyway (shopify.dev/docs/api/usage/
    # pagination-graphql, "Pagination limits").
    MAX_ORDER_PAGES = 40

    # The most requests one fetch makes for the line items of orders with more than the 100
    # read with the order: 250 more line items each.
    MAX_LINE_ITEM_PAGES = 40

    # The longest one fetch reads for, in seconds: checked before each request, so a fetch
    # starts no request more than 60 s after it began. A request already sent is not cut
    # short (it runs until it is answered or RetryableClient gives up on it): cancelled, it
    # would count as a failure of the store's circuit breaker, which the store's syncs and
    # price pushes go through too. The caller (workers/tasks/outcome_measurement_tasks.py)
    # measures one outcome after another in one Celery run limited to 270 s
    # (CELERY_TASK_SOFT_TIME_LIMIT; 300 s hard), with up to two fetches per outcome (the
    # baseline and the window), which so start requests for two minutes at most. An outcome
    # whose sales cannot be read in that time ends with None, instead of running the task
    # into its soft limit and staying due, first in line (oldest first), for the next run too.
    TIME_BUDGET_SECONDS = 60.0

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
            when that cannot be had: a range that is not two date-times in order, a request
            that failed, an answer that cannot be read, more than MAX_ORDER_PAGES pages of
            orders or MAX_LINE_ITEM_PAGES pages of line items, TIME_BUDGET_SECONDS spent.
            Never the total of part of the range. Each None is logged with the reason.

        Requires: read_orders scope.
        """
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

        sales = _Sales(self._gid("Product", external_product_id), start, end)
        try:
            async with RetryableClient(store_url, "shopify", self.retry_config, 30.0) as rc:
                await self._read_sales(rc, shop_domain, access_token, sales)
        except _NoTotalError as stop:
            logger.warning(
                "fetch_product_sales_data for shop=%s product=%s: %s; no total is returned",
                shop_domain,
                external_product_id,
                stop,
            )
            return None
        except (CircuitOpenError, httpx.HTTPStatusError, httpx.RequestError, ValueError) as exc:
            logger.warning(
                "fetch_product_sales_data for shop=%s product=%s failed on request %d: %s",
                shop_domain,
                external_product_id,
                sales.requests,
                _failure(exc, access_token),
            )
            return None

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

    async def _read_sales(self, rc: RetryableClient, shop_domain: str, access_token: str, sales: "_Sales") -> None:
        """Every page of orders of the range into `sales`, and every line item of each order."""
        started = monotonic()
        variables: dict = {"query": sales.search_query}
        for _page in range(self.MAX_ORDER_PAGES):
            self._within_budget(started, sales)
            sales.requests += 1
            data = await self._graphql(rc, shop_domain, access_token, self._ORDERS_QUERY, variables)
            orders, after = _connection(data.get("orders"), "orders")
            for order in orders:
                more = sales.add_order(order)
                while more is not None:
                    if sales.line_item_pages >= self.MAX_LINE_ITEM_PAGES:
                        raise _NoTotalError(
                            f"the orders of the range have more than {self.MAX_LINE_ITEM_PAGES} further pages "
                            "of line items"
                        )
                    self._within_budget(started, sales)
                    sales.requests += 1
                    sales.line_item_pages += 1
                    order_id, line_items_after = more
                    data = await self._graphql(
                        rc,
                        shop_domain,
                        access_token,
                        self._ORDER_LINE_ITEMS_QUERY,
                        {"id": order_id, "after": line_items_after},
                    )
                    more = sales.add_order_line_items(order_id, data.get("order"))
            if after is None:
                return
            variables = {"query": sales.search_query, "after": after}
        raise _NoTotalError(f"the range has more than {self.MAX_ORDER_PAGES} pages of 250 orders")

    def _within_budget(self, started: float, sales: "_Sales") -> None:
        """Before a request: _NoTotalError once TIME_BUDGET_SECONDS have passed since `started`."""
        if monotonic() - started >= self.TIME_BUDGET_SECONDS:
            requests = f"{sales.requests} request" + ("" if sales.requests == 1 else "s")
            raise _NoTotalError(f"the time budget of {self.TIME_BUDGET_SECONDS:g} s was spent after {requests}")


class _Sales:
    """The product's sales in the orders of a range, summed as they are read."""

    def __init__(self, product_gid: str, start: datetime, end: datetime) -> None:
        self.product_gid = product_gid
        self.start = start
        self.end = end
        # Written from the parsed date-times only: digits, "-", ":", "T" and "Z" between the quotes.
        self.search_query = f"created_at:>='{_search_time(start)}' AND created_at:<='{_search_time(end)}'"
        self.revenue = Decimal("0")
        self.units = 0
        self.requests = 0  # requests sent (or about to be)
        self.line_item_pages = 0  # of them, requests for the further line items of an order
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
            raise _NoTotalError(f"Shopify's answer has no creation time for order {order_id}")
        line_items, after = _connection(order.get("lineItems"), "line items")
        if not self.start <= created_at <= self.end:
            self.outside_range += 1
            return None
        self._add_line_items(line_items)
        return None if after is None else (order_id, after)

    def add_order_line_items(self, order_id: str, order: object) -> tuple[str, str] | None:
        """The answer for an order's further line items: added; (id, cursor) while it has more."""
        if not isinstance(order, dict):
            raise _NoTotalError(f"Shopify's answer has no order {order_id} to read its further line items from")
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


def _failure(exc: Exception, access_token: str) -> str:
    """What failed, in words for the log: one bounded line, never the access token (_remote_text)."""
    if isinstance(exc, CircuitOpenError):
        return "the store's circuit breaker is open; nothing was sent"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"Shopify answered HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.RequestError):
        # The class says what failed; its text is left out (it may be the remote's).
        return f"the request to Shopify failed ({type(exc).__name__})"
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):  # from response.json() in _graphql
        return "Shopify's answer is not JSON"
    return f"{type(exc).__name__}: {_remote_text(str(exc), access_token)}"
