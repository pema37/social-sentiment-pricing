# backend/services/integration/woocommerce_orders.py

"""
A product's sales in the orders of a WooCommerce store, for the outcome measurement (BUG-933).

The rules are those of shopify_orders.py: the sales of every order created in the range, or
None when they can never be had, or SalesDataUnavailableError when they cannot be had now; never
the total of part of the range; never longer than MAX_SALES_FETCH_SECONDS.

Which orders count. Shopify makes an order when a checkout is completed, and all of them count
there: cancelled, refunded and test ones too, with the quantities first ordered. WooCommerce makes
one before the payment, so here an order counts when its status is one of SALE_STATUSES, or when
it was paid, whatever its status is now (cancelled since, or a plugin's own status). An unpaid
one with a plugin's own status may be either (cash on delivery "shipped", or a quote): no total.
What differs from Shopify:
  - an order cancelled before a payment was recorded does not count: WooCommerce does not tell
    one the merchant cancelled from a checkout the customer left;
  - an order in the trash is not in the answer;
  - a payment gateway's test order cannot be told from another one, and counts, as Shopify's do.

Revenue is the line items' subtotal: before discounts, as Shopify's figure, and without taxes.
Shopify's figure has the taxes in it in a shop whose prices include them. It is in the currency
of the orders, which a plugin can make another than the store's: the answer names it.
"""

import json
import logging
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from time import monotonic

import httpx

from .circuit_breaker import CircuitOpenError
from .http_client import RetryableClient, StoreUrlNotAllowedError
from .shopify_orders import (
    SALES_FETCH_RETRY_CONFIG,
    SALES_FETCH_TIMEOUT_SECONDS,
    SalesDataUnavailableError,
    _CutShortError,
    _instant,
    _NoTotalError,
    _OutOfTimeError,
    _SalesRequests,
)

logger = logging.getLogger(__name__)

# The statuses of a sale: paid and to be sent, waiting for a bank transfer or a cheque, done, and
# refunded since. Not pending (no payment yet), failed, cancelled and checkout-draft.
SALE_STATUSES = frozenset({"processing", "on-hold", "completed", "refunded"})
NO_SALE_STATUSES = frozenset({"pending", "failed", "cancelled", "checkout-draft", "auto-draft", "trash"})

ORDERS_PER_PAGE = 100  # the most WooCommerce's list gives at once
MAX_ORDER_PAGES = 100  # about as many orders as a Shopify fetch reads, here only those with the product

# "after" and "before" are read in the store's own time zone; WooCommerce before 5.8 does not know
# dates_are_gmt, which makes them UTC. So the range asked for is wider by the largest offset of a
# time zone, and a second because both ends are exclusive; an order counts by its own UTC time.
_WIDER_BY = timedelta(hours=14, seconds=1)


class _OrdersChangedError(Exception):
    """The list changed while it was read, or lacks orders it counts: one may have been missed."""


async def fetch_product_sales(
    *,
    store_url: str,
    orders_url: str,
    keys: tuple[str, str],
    external_product_id: str,
    created_at_min: str,
    created_at_max: str,
) -> dict | None:
    """
    {"revenue": Decimal, "units": int, "currency": str, or None without sales} of the product, all
    its variations included, in the orders created from created_at_min to created_at_max (ISO 8601,
    both inclusive, to the whole second), None, or SalesDataUnavailableError. Each failure is logged, without the store's address or text.
    """
    started = monotonic()
    start, end = _instant(created_at_min), _instant(created_at_max)
    if start is None or end is None or start > end:
        logger.warning("WooCommerce sales: the range is not two ISO 8601 date-times in order; nothing was sent")
        return None
    if not (external_product_id.isascii() and external_product_id.isdecimal()):
        logger.warning("WooCommerce sales: the product's id is not a number; nothing was sent")
        return None

    sales = _Sales(int(external_product_id), start, end)
    failure: tuple[str | None, str] | None = None
    try:
        # As in shopify_orders.py: _SalesRequests puts the store's circuit breaker around each request.
        async with RetryableClient(
            store_url, "woocommerce", SALES_FETCH_RETRY_CONFIG, SALES_FETCH_TIMEOUT_SECONDS, use_circuit_breaker=False
        ) as client:
            await _read_orders(_SalesRequests(client, store_url, started), orders_url, keys, sales)
    except _NoTotalError as stop:
        logger.warning("WooCommerce sales of product %s: %s; no total is returned", external_product_id, stop)
        return None
    except (
        _OrdersChangedError,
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
            "WooCommerce sales of product %s: %s; %s",
            external_product_id,
            what,
            "no total is returned" if unavailable is None else "they may be read later",
        )
        if unavailable is None:
            return None
        raise SalesDataUnavailableError(unavailable)
    return {"revenue": sales.revenue, "units": sales.units, "currency": sales.currency}


async def _read_orders(requests: _SalesRequests, orders_url: str, keys: tuple[str, str], sales: "_Sales") -> None:
    """
    Every page of the range's orders with the product into `sales`. Each page begins with the last
    order of the one before: with another one there, orders left the list or came into it below,
    and one between the pages may be missed.
    """
    params = {
        "product": sales.product_id,
        "status": "any",
        "after": _query_time(sales.start - _WIDER_BY),
        "before": _query_time(sales.end + _WIDER_BY),
        "dates_are_gmt": "true",
        # By id: orders can share a creation time, and a new one then comes last.
        "orderby": "id",
        "order": "asc",
        "per_page": ORDERS_PER_PAGE,
        "_fields": "id,status,date_created_gmt,date_paid_gmt,currency,line_items",  # no customer data
    }
    last_id: int | None = None
    for _ in range(MAX_ORDER_PAGES):
        already = len(sales.read)
        response = await requests.get(orders_url, auth=keys, params={**params, "offset": max(already - 1, 0)})
        orders = response.json()
        if not isinstance(orders, list):
            raise _NoTotalError("the store's answer has no list of orders")
        for order in orders:
            sales.add_order(order)
        if last_id is not None and (not orders or orders[0]["id"] != last_id):
            raise _OrdersChangedError
        nothing_new = len(sales.read) == already
        total = _count(response, "X-WP-Total")
        # Some hosts strip the count: read on until a page has nothing new.
        if nothing_new if total is None else len(sales.read) >= total:
            return
        if nothing_new:
            raise _OrdersChangedError
        last_id = orders[-1]["id"]
    raise _NoTotalError(f"the range has more than {MAX_ORDER_PAGES} pages of {ORDERS_PER_PAGE} orders")


class _Sales:
    """The product's sales in the orders of a range, summed as they are read."""

    def __init__(self, product_id: int, start: datetime, end: datetime) -> None:
        self.product_id = product_id
        self.start = start
        self.end = end
        self.revenue = Decimal("0")
        self.units = 0
        self.read: set[int] = set()  # the ids of the orders read
        self.currency: str | None = None

    def add_order(self, order: object) -> None:
        order_id = order.get("id") if isinstance(order, dict) else None
        if not isinstance(order_id, int):
            raise _NoTotalError("the store's answer has an order without an id")
        if order_id in self.read:
            return
        self.read.add(order_id)
        created_at = _instant(order.get("date_created_gmt"))
        if created_at is None:
            raise _NoTotalError("the store's answer has no creation time for an order")
        if not self.start <= created_at <= self.end or not _is_sale(order):
            return
        line_items = order.get("line_items")
        if not isinstance(line_items, list):
            raise _NoTotalError("the store's answer has an order without line items")
        for item in line_items:
            # A variation's line item has its product's id here, and its own in variation_id.
            product_id = item.get("product_id") if isinstance(item, dict) else None
            if not isinstance(product_id, int):
                raise _NoTotalError("the store's answer has a line item without its product")
            if product_id == self.product_id:
                self._add_line_item(item, order.get("currency"))

    def _add_line_item(self, item: dict, currency: object) -> None:
        quantity, subtotal = item.get("quantity"), _amount(item.get("subtotal"))
        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 0:
            raise _NoTotalError("the store's answer has a line item of the product without a quantity")
        if subtotal is None or not isinstance(currency, str):
            raise _NoTotalError("the store's answer has a line item of the product without an amount")
        if self.currency not in (None, currency):  # a plugin sells in several
            raise _NoTotalError("the product was sold in more than one currency")
        self.currency = currency
        self.units += quantity
        self.revenue += subtotal


def _is_sale(order: dict) -> bool:
    status = order.get("status")
    if not isinstance(status, str):
        raise _NoTotalError("the store's answer has an order without a status")
    if status in SALE_STATUSES or order.get("date_paid_gmt"):
        return True
    if status not in NO_SALE_STATUSES:
        raise _NoTotalError("an unpaid order has a status WooCommerce does not know")
    return False


def _query_time(instant: datetime) -> str:
    """Without an offset: WordPress would turn a time that has one into the store's own time zone."""
    return instant.replace(tzinfo=None).isoformat(timespec="seconds")


def _count(response: httpx.Response, header: str) -> int | None:
    value = response.headers.get(header, "")
    return int(value) if value.isascii() and value.isdecimal() else None


def _amount(value: object) -> Decimal | None:
    """A finite amount, which WooCommerce sends as text; None if it is not one."""
    if not isinstance(value, str):
        return None
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return None
    return amount if amount.is_finite() else None


def _failure(exc: Exception) -> tuple[str | None, str]:
    """
    The reason of the SalesDataUnavailableError to raise, None when trying again would not change
    it, and what failed in fixed words for the log. As shopify_orders._failure, with two more that
    may pass: a 403, which a host's firewall answers too, and a refused address, which is also what
    a store's name that cannot be looked up gives (StoreUrlNotAllowedError).
    """
    unavailable = SalesDataUnavailableError
    if isinstance(exc, _OrdersChangedError):
        return unavailable.STORE_ERROR, "the list of orders changed while it was read, or was not whole"
    if isinstance(exc, _OutOfTimeError):
        return unavailable.OUT_OF_TIME, "the time left of the fetch does not cover the next request"
    if isinstance(exc, _CutShortError):
        return unavailable.OUT_OF_TIME, "a request was not answered in the time it was given"
    if isinstance(exc, CircuitOpenError):
        return unavailable.CIRCUIT_OPEN, "the store's circuit breaker is open"
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        what = f"the store answered HTTP {status}"
        if status in (401, 403):
            return unavailable.CREDENTIALS_REFUSED, what
        if status == 429:
            return unavailable.RATE_LIMITED, what
        if status == 408 or status >= 500:
            return unavailable.STORE_ERROR, what
        return None, what
    if isinstance(exc, httpx.RequestError):
        return unavailable.CONNECTION_FAILED, f"the request failed ({type(exc).__name__})"
    if isinstance(exc, StoreUrlNotAllowedError):
        return unavailable.CONNECTION_FAILED, "the store's address was refused or not found; nothing was sent"
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return None, "the store's answer is not JSON"
    return None, f"the request failed ({type(exc).__name__})"
