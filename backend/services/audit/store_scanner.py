"""
Store Scanner — fetches public product catalogs from Shopify / WooCommerce.

No API keys required. Uses the public storefront JSON endpoints:
  - Shopify:      GET https://{store}/products.json?limit=30
  - WooCommerce:  GET https://{store}/wp-json/wc/store/products?per_page=30

SECURITY (2026-12-01): this runs behind the public, unauthenticated
GET /api/v1/audit/price-check/stream, for any store URL a stranger types. Nothing was
checked before: the caller chose scheme, host, port, path and query (the fixed suffix was
appended to whatever was typed), every request followed up to 20 redirects to any
address, bodies were read whole whatever their size or encoding, there was no deadline,
and exception text and the store's HTTP status went back into the stream. Now:

  * every request goes through core.safe_fetch: each hop's host must be public by every
    address it resolves to, the connection goes to the address that was checked (there is
    no second lookup to answer differently), at most MAX_STORE_REDIRECTS redirects, each
    checked the same way, and the body, its encoding and its JSON are bounded;
  * the URL is rebuilt from the scheme and the host the caller typed, as the prospect
    audit does: port, user, path, query and fragment are dropped;
  * one request per platform, Shopify first, then WooCommerce: the catalogue answer that
    identifies the platform is the one that is read, and MAX_PRODUCTS caps the rows read,
    not only the limit asked for; one more to a Shopify store, for its currency (BUG-686);
  * one deadline for the whole scan (SCAN_DEADLINE_SECONDS); at most
    MAX_CONCURRENT_STORE_FETCHES fetches at once in the process, and a scan keeps no
    answer while it waits for its next fetch, so memory does not grow with the scans in
    flight;
  * what a store answers is hostile until checked: a row that is not a usable product is
    skipped, never raised on; text is taken only as text, numbers only as short numbers,
    and URLs handed on to a browser (a product page, an image) only as http(s);
  * the caller gets fixed messages only; what failed goes to the log: the type of an error
    and of its cause, and the text only of core.safe_fetch's own errors (BUG-711).
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlparse, urlsplit

from core import safe_fetch, url_validation
from services.price_text import currency_code

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

MAX_PRODUCTS = 30
USER_AGENT = "ActualPrice-Scanner/1.0 (+https://getactualprice.com)"

# ── Limits ────────────────────────────────────────────────────────────

# Everything a scan does, both platforms and every redirect, DNS and waiting for a turn
# included. (httpx's own timeout, 15 s, is per socket operation: a store sending a byte
# now and then held a scan open indefinitely.)
SCAN_DEADLINE_SECONDS = 30.0
CURRENCY_DEADLINE_SECONDS = 5.0  # of these, what the question for a Shopify store's currency may take
MAX_STORE_REDIRECTS = 3  # e.g. http -> https -> www, or myshopify.com -> the store's own domain
# Decoded bytes of one catalogue answer. Public Shopify stores answered 0.6 to 1.7 MB for
# 250 products (measured for the prospect audit, which has the same cap); 30 products are a
# fraction of that. The cap stops a hostile host, it is not meant to be tight.
MAX_STORE_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_STORE_WIRE_BYTES = MAX_STORE_RESPONSE_BYTES + safe_fetch.WIRE_BYTES_OVER_THE_BODY
# Values in one catalogue answer (core.safe_fetch.parse_json counts them before parsing):
# what bounds the time a parse holds the event loop, and the memory it takes. 250 products
# with 250 variants each measured 1.2 million (safe_fetch's default, 2,000,000, is sized
# for the prospect audit's 250 products); 30 such products are about 150,000 to 190,000.
MAX_STORE_JSON_VALUES = 500_000
# A fetch holds a lookup thread, an answer of up to MAX_STORE_RESPONSE_BYTES and what it
# parses to (several times that), and a share of the event loop; the others wait their
# turn, inside their deadline. A scan keeps no answer while it waits for its next fetch
# (see scan_store), so these slots bound the memory answers take, however many scans are
# in flight. The lookup threads are the scanner's own: anyone can make it look up a name
# of their choosing, and a lookup that never gets an answer keeps its thread after the
# fetch has given up, so the lookups of the API's other fetches must not depend on these.
MAX_CONCURRENT_STORE_FETCHES = 4
STORE_LOOKUP_THREADS = MAX_CONCURRENT_STORE_FETCHES
# A store URL longer than this is no store URL (the route stores at most 500 characters).
# Checked before urllib parses it, as is the count of characters that are not ASCII
# (urllib normalises a non-ASCII host part in time quadratic in its length).
MAX_STORE_URL_INPUT_LENGTH = 2048

# What is taken from a store's answer.
MAX_TEXT_LENGTH = 500  # a title, product type or vendor
MAX_PRICE_TEXT_LENGTH = 64  # "19.99": a longer text is no price
MAX_URL_LENGTH = 2048  # a product page or image URL
MAX_HANDLE_LENGTH = 255  # Shopify's limit for a product handle
MAX_CATEGORIES = 10  # WooCommerce categories joined into product_type
# Turning a JSON number into anything costs time that grows with its digits, on the event
# loop: numbers are taken only up to 30 digits, text only as text.
_LARGEST_NUMBER_TAKEN = 10**30

_fetch_slots = safe_fetch.FetchSlots(MAX_CONCURRENT_STORE_FETCHES)
_lookups = safe_fetch.LookupPool(STORE_LOOKUP_THREADS, "price-check-dns")

# ── What the caller is told (fixed texts: nothing from the store, the URL or an exception) ──

DETECTION_FAILED = (
    "Could not detect a Shopify or WooCommerce store at this URL. "
    "Make sure the store is public and not password-protected."
)
NO_PRODUCTS = (
    "Found a {platform} store but no products. The catalog may be empty or the store may be password-protected."
)
TIMED_OUT = "Store took too long to respond. Please try again."
SCAN_FAILED = "Could not scan the store. Please try again."

_LEADING_SCHEME = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://")
# An absolute http(s) URL with a host, and nothing a browser could read another way: no
# control character or space anywhere, and no user part or backslash before the path.
_BROWSER_URL = re.compile(r"https?://[^\x00-\x20\x7f-\x9f\\/?#@]+(?:[/?#][^\x00-\x20\x7f-\x9f]*)?", re.IGNORECASE)


# ── Data classes ──────────────────────────────────────────────────────


@dataclass
class ScannedProduct:
    title: str
    price: float
    compare_at_price: float | None = None
    product_type: str = ""
    vendor: str = ""
    image_url: str = ""
    url: str = ""
    currency: str = ""  # ISO 4217; "" when the store does not say


@dataclass
class ScanResult:
    store_name: str = ""
    store_url: str = ""
    platform: str = "unknown"  # "shopify" | "woocommerce" | "unknown"
    products: list[ScannedProduct] = field(default_factory=list)
    error: str = ""


# ── URL normalisation ─────────────────────────────────────────────────


def _store_origin(raw: str) -> tuple[str, str] | None:
    """
    The scheme and host of the store the caller typed, or None when it names none.

    A bare host gets https://; anything else must already be http(s). Only a scheme at the
    very start counts ("shop.example/?ref=https://x" is a bare host, "shop.example:443"
    too). Nothing else typed is kept, but a URL whose port is not a port is no URL
    ("javascript:alert(1)" would otherwise be host "javascript").
    """
    url = raw.strip()
    if len(url) > MAX_STORE_URL_INPUT_LENGTH or url_validation.non_ascii_characters(url) > (
        url_validation.MAX_NON_ASCII_IN_URL
    ):
        return None
    if not _LEADING_SCHEME.match(url):
        url = f"https://{url}"
    try:
        parts = urlsplit(url)
        host = parts.hostname
        _ = parts.port  # raises for a port that is not a number from 0 to 65535
    except ValueError:  # e.g. "https://[" -> "Invalid IPv6 URL"
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    return parts.scheme, host


def _extract_store_name(url: str) -> str:
    """Best-effort store name from the URL hostname."""
    parsed = urlparse(url)
    host = parsed.hostname or ""
    # Remove common suffixes
    name = re.sub(r"\.(myshopify\.com|com|net|org|co|io|store|shop)$", "", host)
    name = name.replace("www.", "").replace("-", " ").replace(".", " ")
    return name.strip().title() or "Unknown Store"


def _what_failed(error: BaseException) -> str:
    """
    A failure for a log line: the type of the error, with its sentence when it is one of
    safe_fetch's, and the type of its cause. No other text: it may come from the store, and
    the UnicodeDecodeError behind a body that is not UTF-8 holds the whole body.
    """
    described = type(error).__name__
    if isinstance(error, safe_fetch.SafeFetchError):
        described += f"({str(error)!r})"
    if error.__cause__ is not None:
        described += f" from {type(error.__cause__).__name__}"
    return described


# ── What is taken from a store's answer ───────────────────────────────


def _text(value: object, default: str) -> str:
    return value[:MAX_TEXT_LENGTH] if isinstance(value, str) and value else default


def _amount(value: object) -> float | None:
    """A finite number from a price field: text of a number, a JSON number, or None."""
    if isinstance(value, str):
        if len(value) > MAX_PRICE_TEXT_LENGTH:
            return None
        try:
            number = float(value)
        except ValueError:
            return None
    elif isinstance(value, float):
        number = value
    elif type(value) is int and -_LARGEST_NUMBER_TAKEN < value < _LARGEST_NUMBER_TAKEN:  # not a bool
        number = float(value)
    else:
        return None
    return number if math.isfinite(number) else None


def _browser_url(value: object) -> str:
    """`value` if it is an http(s) URL that may be handed to a browser as it is, else ""."""
    if isinstance(value, str) and len(value) <= MAX_URL_LENGTH and _BROWSER_URL.fullmatch(value):
        return value
    return ""


def _first_image_url(row: dict) -> str:
    images = row.get("images")
    if isinstance(images, list) and images and isinstance(images[0], dict):
        return _browser_url(images[0].get("src"))
    return ""


def _shopify_product_url(base_url: str, handle: object) -> str:
    """The product's page on the store the caller typed; the handle percent-quoted, so it stays one path segment."""
    if not isinstance(handle, str) or not handle or len(handle) > MAX_HANDLE_LENGTH:
        return ""
    try:
        return f"{base_url}/products/{quote(handle, safe='')}"
    except UnicodeEncodeError:  # a lone surrogate ("\ud800" is valid JSON): no page, the product stays
        return ""


def _shopify_product(row: object, base_url: str) -> ScannedProduct | None:
    """One row of a Shopify /products.json answer as a product, or None when it is not a usable one."""
    if not isinstance(row, dict):
        return None
    variants = row.get("variants")
    if not isinstance(variants, list) or not variants or not isinstance(variants[0], dict):
        return None
    variant = variants[0]  # the first variant's price
    price = _amount(variant.get("price", "0"))
    if price is None or price <= 0:
        return None
    compare_at = _amount(variant.get("compare_at_price"))
    return ScannedProduct(
        title=_text(row.get("title"), "Untitled"),
        price=price,
        compare_at_price=compare_at if compare_at is not None and compare_at > 0 else None,
        product_type=_text(row.get("product_type"), ""),
        vendor=_text(row.get("vendor"), ""),
        image_url=_first_image_url(row),
        url=_shopify_product_url(base_url, row.get("handle")),
    )


def _woocommerce_product(row: object, base_url: str) -> ScannedProduct | None:
    """One row of a WooCommerce Store API answer as a product, or None when it is not a usable one."""
    if not isinstance(row, dict):
        return None
    prices = row.get("prices")
    if not isinstance(prices, dict):
        prices = {}
    # The Store API gives prices in the currency's minor unit, as text: cents, but whole yen.
    decimals = prices.get("currency_minor_unit")
    unit = 10 ** (decimals if type(decimals) is int and 0 <= decimals <= 4 else 2)
    amount = _amount(prices.get("price", "0"))
    if amount is None or amount / unit <= 0:
        return None
    price = amount / unit
    regular = _amount(prices.get("regular_price", "0"))
    compare_at = regular / unit if regular is not None and regular / unit > price else None
    categories = row.get("categories")
    names = []
    if isinstance(categories, list):
        for category in categories[:MAX_CATEGORIES]:
            name = category.get("name") if isinstance(category, dict) else None
            if isinstance(name, str) and name:
                names.append(name[:MAX_TEXT_LENGTH])
    return ScannedProduct(
        title=_text(row.get("name"), "Untitled"),
        price=price,
        compare_at_price=compare_at,
        product_type=", ".join(names)[:MAX_TEXT_LENGTH],
        vendor="",
        image_url=_first_image_url(row),
        url=_browser_url(row.get("permalink")),
        currency=currency_code(prices.get("currency_code")) or "",
    )


def _products(rows: list, read_row, base_url: str) -> list[ScannedProduct]:
    """The usable products among the first MAX_PRODUCTS rows; a row that cannot be read is skipped."""
    products = []
    for row in rows[:MAX_PRODUCTS]:
        try:
            product = read_row(row, base_url)
        except Exception:  # whatever a store sends, a bad row is skipped, never raised on
            continue
        if product is not None:
            products.append(product)
    return products


def shopify_catalogue(data: object, base_url: str) -> list[ScannedProduct] | None:
    """None when `data` is not a Shopify /products.json answer (a JSON object with "products"), else its products."""
    if not isinstance(data, dict) or "products" not in data:
        return None
    rows = data["products"]
    return _products(rows, _shopify_product, base_url) if isinstance(rows, list) else []


def _woocommerce_catalogue(data: object, base_url: str) -> list[ScannedProduct] | None:
    """None when `data` is not a WooCommerce Store API answer (a non-empty JSON list), else its products."""
    if not isinstance(data, list) or not data:
        return None
    return _products(data, _woocommerce_product, base_url)


# Shopify first (more common), then WooCommerce.
_PLATFORMS = (
    ("shopify", f"/products.json?limit={MAX_PRODUCTS}", shopify_catalogue),
    ("woocommerce", f"/wp-json/wc/store/products?per_page={MAX_PRODUCTS}", _woocommerce_catalogue),
)


# ── Fetching ──────────────────────────────────────────────────────────


async def _get_json(url: str, deadline_at: float) -> object:
    """GET `url` through core.safe_fetch with what remains of the scan's deadline (FetchTimeoutError when nothing does)."""
    remaining = deadline_at - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise safe_fetch.FetchTimeoutError("the remote host did not answer in time")
    return await safe_fetch.fetch_json(
        url,
        headers={"Accept": "application/json"},
        user_agent=USER_AGENT,
        max_bytes=MAX_STORE_RESPONSE_BYTES,
        max_wire_bytes=MAX_STORE_WIRE_BYTES,
        max_json_tokens=MAX_STORE_JSON_VALUES,
        deadline=remaining,
        max_redirects=MAX_STORE_REDIRECTS,
        slots=_fetch_slots,
        lookups=_lookups,
    )


async def shopify_currency(products: list[ScannedProduct], get_json: Callable[[str], Awaitable[Any]]) -> str:
    """
    The currency of a Shopify catalogue's prices, which it does not name: the one that the first product's own JSON
    gives beside the same price. (A store can have other prices for each country; both answers are for this server's.)
    "" when it cannot be had. `get_json` fetches a URL, in CURRENCY_DEADLINE_SECONDS.
    """
    product = next((product for product in products if product.url), None)
    if product is None:
        return ""
    try:
        variant = (await get_json(f"{product.url}.json"))["product"]["variants"][0]
        return currency_code(variant["price_currency"]) or "" if _amount(variant["price"]) == product.price else ""
    except (safe_fetch.SafeFetchError, LookupError, TypeError) as error:  # no answer, or none of this shape
        logger.info("A Shopify store did not say its currency: %s", _what_failed(error))
        return ""


# ── Public API ────────────────────────────────────────────────────────


async def scan_store(raw_url: str) -> ScanResult:
    """
    Scan a public storefront and return up to MAX_PRODUCTS products.

    Works with both Shopify and WooCommerce stores.
    No authentication required — uses publicly accessible JSON endpoints.
    Never raises for what the caller typed or the store answered: `error` then holds one
    of the fixed messages above.
    """
    origin = _store_origin(raw_url)
    if origin is None:
        logger.warning("Price check store URL refused: unsupported URL %r", raw_url[:100])
        return ScanResult(store_name="Unknown Store", error=DETECTION_FAILED)

    scheme, host = origin
    base_url = f"{scheme}://[{host}]" if ":" in host else f"{scheme}://{host}"
    result = ScanResult(store_name=_extract_store_name(base_url), store_url=base_url)
    # The host is logged quoted (!r): it is what the caller typed.
    deadline_at = asyncio.get_running_loop().time() + SCAN_DEADLINE_SECONDS
    timed_out = False

    try:
        for platform, path, read_catalogue in _PLATFORMS:
            try:
                # Read as soon as it is parsed, and held by no name: while a scan waits for its
                # next fetch (for a fetch slot, too), it keeps no store's answer, which can
                # take tens of MB parsed (see MAX_CONCURRENT_STORE_FETCHES).
                products = read_catalogue(await _get_json(f"{base_url}{path}", deadline_at), base_url)
            except safe_fetch.UnsafeUrlError as error:
                # The store's host, or where it redirected, is not one a request may go to
                # (or does not resolve): the other platform's URL is on the same host.
                logger.warning("Price check store URL refused for %r: %s", host, _what_failed(error))
                break
            except safe_fetch.FetchTimeoutError:
                timed_out = True
                logger.warning("Price check: %s catalogue of %r not fetched in time", platform, host)
                continue
            except safe_fetch.HTTPStatusError as error:
                logger.info("Price check: %s catalogue of %r answered HTTP %d", platform, host, error.status_code)
                continue
            except safe_fetch.SafeFetchError as error:  # refused answer, failed connection
                logger.info("Price check: %s catalogue of %r not read: %s", platform, host, _what_failed(error))
                continue
            if products is not None:
                result.platform = platform
                result.products = products
                break
        if result.platform == "shopify":
            deadline_at = min(deadline_at, asyncio.get_running_loop().time() + CURRENCY_DEADLINE_SECONDS)
            currency = await shopify_currency(result.products, lambda url: _get_json(url, deadline_at))
            for product in result.products:
                product.currency = currency
    except Exception as error:  # nothing the store sends should get here: a fixed message all the same
        logger.error("Unexpected error scanning %r: %s", host, _what_failed(error))
        result.error = SCAN_FAILED
        return result

    if result.platform == "unknown":
        result.error = TIMED_OUT if timed_out else DETECTION_FAILED
        return result

    if not result.products:
        result.error = NO_PRODUCTS.format(platform=result.platform)

    logger.info("Scanned %r (%s): %d products found", host, result.platform, len(result.products))
    return result
