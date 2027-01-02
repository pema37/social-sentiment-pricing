"""
Prospect Audit Service (Public / Unauthenticated)

Lightweight pricing audit that doesn't require authentication.
Two input modes:
  A) Shopify store URL → fetch /products.json (public endpoint)
  B) CSV paste → list of {name, price, sku}

For each product, we search our existing competitor price data
to find market comparisons. If no internal data matches, we use
the product catalog itself to compute relative positioning
(cheapest vs most expensive in their own store).

This is the top-of-funnel lead magnet.
"""

import re
from decimal import ROUND_HALF_UP, Decimal
from typing import NamedTuple
from urllib.parse import urlparse

from core import safe_fetch
from core.logging import get_logger
from schemas.prospect_audit import (
    ProspectAuditRequest,
    ProspectAuditTeaser,
    ProspectProductResult,
    ProspectProductRow,
)
from services.audit.store_scanner import CURRENCY_DEADLINE_SECONDS, shopify_catalogue, shopify_currency

logger = get_logger(__name__)

# ── Constants ─────────────────────────────────────────────────
ZERO = Decimal("0")
ONE = Decimal("1")
HUNDRED = Decimal("100")
ALIGNMENT_THRESHOLD = Decimal("0.02")  # ±2%
ELASTICITY_FACTOR = Decimal("0.015")
DEFAULT_DAILY_UNITS = 3  # Assumed: nobody tells the sales of an unknown store
SHOPIFY_PRODUCTS_LIMIT = 250  # Max per page from Shopify
MAX_STORE_REDIRECTS = 3  # e.g. http -> https -> www, or myshopify.com -> custom domain
# Decoded bytes. Three large public Shopify stores answered 0.6 to 1.7 MB for 250
# products (measured 2026-11-30); the cap is there to stop a hostile host, not to be tight.
MAX_STORE_RESPONSE_BYTES = 10 * 1024 * 1024
STORE_FETCH_DEADLINE_SECONDS = 20.0  # whole fetch, all hops (httpx's timeout is per socket operation)
# Everything read from the socket for one fetch, all hops: the body with its chunk framing
# and TLS records, headers, handshakes.
MAX_STORE_WIRE_BYTES = MAX_STORE_RESPONSE_BYTES + safe_fetch.WIRE_BYTES_OVER_THE_BODY
# A fetch holds a DNS lookup thread, up to MAX_STORE_RESPONSE_BYTES of memory and a share
# of the event loop. The others wait their turn, inside their own deadline.
MAX_CONCURRENT_STORE_FETCHES = 2
# Anyone can make this endpoint look up a name of their choosing, and a lookup that never
# gets an answer holds its thread after the fetch has given up on it. So the store fetch
# has lookup threads of its own: however many of them a caller keeps busy, the lookups of
# every other user of core.safe_fetch do not wait for them.
STORE_LOOKUP_THREADS = MAX_CONCURRENT_STORE_FETCHES
STORE_USER_AGENT = "ActualPrice-Audit/1.0"
_LEADING_SCHEME = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://")
# Turning a JSON number into text takes time quadratic in its digits, on the event loop: a
# title that was a list of 2,400 numbers of 4,300 digits each cost 1.2 s. So a store's
# title and SKU are taken only as text (a SKU also as a number of at most 30 digits) and its
# price only as text or a number (an integer of at most 30 digits), before anything turns
# them into text. Anything else is no title, no SKU, or no price.
_LARGEST_NUMBER_TAKEN = 10**30

_fetch_slots = safe_fetch.FetchSlots(MAX_CONCURRENT_STORE_FETCHES)
_lookups = safe_fetch.LookupPool(STORE_LOOKUP_THREADS, "prospect-store-dns")


def _what_failed(error: Exception) -> str:
    """
    A fetch failure for a log line: safe_fetch's own sentence, or the type of any other error,
    and the type of its cause. The text of either may come from the remote.
    """
    described = repr(str(error)) if isinstance(error, safe_fetch.SafeFetchError) else type(error).__name__
    cause = error.__cause__
    return described if cause is None else f"{described} ({type(cause).__name__})"


def _short_integer(value: object) -> bool:
    """An int (not a bool) of at most 30 digits: cheap to turn into text."""
    return type(value) is int and -_LARGEST_NUMBER_TAKEN < value < _LARGEST_NUMBER_TAKEN


def lost_revenue_a_month(result: ProspectProductResult) -> Decimal:
    """
    What a price above the average is taken to lose in 30 days: 1.5% of the assumed sales for every 1%, at most all
    of them (BUG-740: there was no end, and at three times the average price 9 sales a day were lost out of 3).
    0 for any other product.
    """
    if result.gap_type != "overpriced" or result.gap_percent is None:
        return ZERO
    lost_daily = Decimal(str(DEFAULT_DAILY_UNITS)) * min(ELASTICITY_FACTOR * abs(result.gap_percent), ONE)
    return lost_daily * result.your_price * Decimal("30")


class Catalogue(NamedTuple):
    """What a store's public catalogue gave."""

    store_name: str | None
    products: list[ProspectProductRow]
    currency: str | None = None  # of the prices, ISO 4217; None when the store did not say


class ProspectAuditService:
    """
    Generates a lightweight pricing audit for unauthenticated prospects.
    No database required for the basic version — works purely from
    the store's public product data.
    """

    async def generate_teaser(self, request: ProspectAuditRequest) -> ProspectAuditTeaser:
        """
        Generate teaser audit from either Shopify URL or pasted products.
        """
        products: list[ProspectProductRow] = []
        store_name = currency = None

        if request.store_url:
            store_name, products, currency = await self._fetch_shopify_products(request.store_url)
        elif request.products:
            products = request.products

        if not products:
            return ProspectAuditTeaser(
                store_name=store_name,
                total_products_found=0,
                products_with_market_data=0,
                estimated_monthly_impact=ZERO,
                assumed_daily_units=DEFAULT_DAILY_UNITS,
                products_overpriced=0,
                products_underpriced=0,
                top_products=[],
                remaining_products_count=0,
            )

        # Analyze products against each other (internal benchmarking)
        results = self._analyze_products(products)

        # Sort by gap magnitude (worst offenders first)
        results_with_data = [r for r in results if r.gap_type != "no_data"]
        results_with_data.sort(key=lambda r: abs(float(r.gap_percent or 0)), reverse=True)

        overpriced = [r for r in results if r.gap_type == "overpriced"]
        underpriced = [r for r in results if r.gap_type == "underpriced"]

        # Compute estimated monthly impact
        monthly_impact = self._estimate_monthly_impact(results)

        # Average gap across products with data
        avg_gap = None
        if results_with_data:
            avg_gap = (
                sum(abs(r.gap_percent) for r in results_with_data) / Decimal(str(len(results_with_data)))
            ).quantize(Decimal("0.1"))

        # Top 5 for teaser, rest hidden behind email gate
        top_5 = results_with_data[:5]
        remaining = max(0, len(results) - 5)

        return ProspectAuditTeaser(
            store_name=store_name,
            total_products_found=len(products),
            products_with_market_data=len(results_with_data),
            currency=currency,
            estimated_monthly_impact=monthly_impact.quantize(Decimal("0.01")),
            assumed_daily_units=DEFAULT_DAILY_UNITS,
            products_overpriced=len(overpriced),
            products_underpriced=len(underpriced),
            avg_gap_percent=avg_gap,
            top_products=top_5,
            remaining_products_count=remaining,
        )

    def get_all_results(self, products: list[ProspectProductRow]) -> list[ProspectProductResult]:
        """
        Get full results for all products (used for gated PDF).
        """
        results = self._analyze_products(products)
        results.sort(key=lambda r: abs(float(r.gap_percent or 0)), reverse=True)
        return results

    # ══════════════════════════════════════════════════════════
    # SHOPIFY SCRAPER
    # ══════════════════════════════════════════════════════════

    async def _get_public_json(self, url: str, deadline: float | None = None) -> dict:
        """
        GET a JSON object from a public internet host, through core.safe_fetch.

        This endpoint is unauthenticated and fetches whatever host the caller typed, so
        it must not be usable to reach loopback, private-network or cloud-metadata
        addresses (SSRF), directly, through a redirect or through a DNS answer that
        changes between the check and the connection: safe_fetch connects to the address
        it checked. The remote host is not trusted with the API's time, memory or event
        loop either (safe_fetch's bounds, and the limits below).

        The limits are read here, at every call, and handed over.
        """
        data = await safe_fetch.fetch_json(
            url,
            headers={"Accept": "application/json"},
            user_agent=STORE_USER_AGENT,
            max_bytes=MAX_STORE_RESPONSE_BYTES,
            max_wire_bytes=MAX_STORE_WIRE_BYTES,
            deadline=STORE_FETCH_DEADLINE_SECONDS if deadline is None else deadline,
            max_redirects=MAX_STORE_REDIRECTS,
            slots=_fetch_slots,
            lookups=_lookups,
        )
        if not isinstance(data, dict):
            raise safe_fetch.ResponseRefusedError("the response is not a JSON object")
        return data

    async def _fetch_shopify_products(self, store_url: str) -> Catalogue:
        """
        Fetch products from a Shopify store's public /products.json endpoint.

        Fetches from public /products.json (no auth) — distinct from the authenticated
        Admin GraphQL API (2025-10) used for installed merchants via ShopifyService.
        Prospect stores have not installed the app, so no OAuth token exists for them.
        """
        # Normalize URL: a bare host name gets https://, anything else must already be http(s).
        # (Prefixing unconditionally turned "ftp://example.com" into a request to a host
        # literally called "ftp".) Only a scheme at the very start counts, and it is looked
        # for before anything is stripped: "shop.example/?ref=https://x" is a bare host,
        # and "ftp://" must not lose its slashes and be taken for one.
        url = store_url.strip()
        if not _LEADING_SCHEME.match(url):
            url = f"https://{url}"

        try:
            parsed = urlparse(url)
            hostname = parsed.hostname or ""
        except ValueError:  # e.g. "https://[" -> "Invalid IPv6 URL"
            parsed, hostname = None, ""
        if parsed is None or parsed.scheme not in ("http", "https") or not hostname:
            logger.warning(f"Prospect audit store URL rejected: unsupported URL {store_url[:100]!r}")
            return Catalogue(None, [])

        # Extract store name from hostname
        store_name = hostname.replace(".myshopify.com", "").replace("www.", "")
        store_name = store_name.split(".")[0].title()

        origin = f"{parsed.scheme}://{hostname}"
        products_url = f"{origin}/products.json?limit={SHOPIFY_PRODUCTS_LIMIT}"

        # The host name is logged quoted (!r): the caller typed it, and it may hold control characters.
        try:
            data = await self._get_public_json(products_url)

        except (safe_fetch.UnsafeUrlError, safe_fetch.ResponseRefusedError) as e:
            logger.warning(f"Prospect audit store URL rejected for {hostname!r}: {str(e)!r}")
            return Catalogue(store_name, [])
        except safe_fetch.HTTPStatusError as e:
            logger.warning(f"Shopify products.json returned {e.status_code} for {hostname!r}")
            return Catalogue(store_name, [])
        except Exception as e:  # a timeout, a connection that failed, anything unexpected
            logger.warning(f"Failed to fetch products from {hostname!r}: {_what_failed(e)}")
            return Catalogue(store_name, [])

        shopify_products = data.get("products")
        if not isinstance(shopify_products, list):
            shopify_products = []
        rows: list[ProspectProductRow] = []

        # The remote host decides what comes back: take nothing on trust, and turn nothing
        # into text that is not text already or a short number (_LARGEST_NUMBER_TAKEN).
        for p in shopify_products[:SHOPIFY_PRODUCTS_LIMIT]:
            try:
                first_variant = p["variants"][0]
                price = first_variant.get("price", "0")
                if not (isinstance(price, str | float) or _short_integer(price)):
                    continue  # no price: a list, an object, true, null, a long integer
                price = Decimal(str(price))
                if not price.is_finite() or price <= 0:
                    continue
                title = p.get("title")
                sku = first_variant.get("sku")
                rows.append(
                    ProspectProductRow(
                        name=title[:500] if isinstance(title, str) and title else "Unknown",
                        price=price,
                        sku=sku[:100] if isinstance(sku, str) else str(sku) if _short_integer(sku) else None,
                    )
                )
            except Exception:
                continue  # not a Shopify product object

        logger.info(f"Fetched {len(rows)} products from {hostname!r}")
        currency = await shopify_currency(
            shopify_catalogue(data, origin) or [], lambda url: self._get_public_json(url, CURRENCY_DEADLINE_SECONDS)
        )
        return Catalogue(store_name, rows, currency or None)

    # ══════════════════════════════════════════════════════════
    # ANALYSIS ENGINE
    # ══════════════════════════════════════════════════════════

    def _analyze_products(self, products: list[ProspectProductRow]) -> list[ProspectProductResult]:
        """
        Analyze products using internal catalog benchmarking.

        Strategy: Group products by inferred category (from name keywords),
        then compare each product against the group average.
        If only one product in a group, compare against the overall median.
        """
        if not products:
            return []

        prices = [p.price for p in products if p.price > 0]
        if not prices:
            return []

        # Overall stats
        overall_avg = sum(prices) / Decimal(str(len(prices)))

        # Group by category (simple keyword extraction)
        categories = self._categorize_products(products)

        # Compute category averages
        cat_avgs = {}
        for cat, cat_products in categories.items():
            cat_prices = [p.price for p in cat_products if p.price > 0]
            if cat_prices:
                cat_avgs[cat] = sum(cat_prices) / Decimal(str(len(cat_prices)))

        # Build results
        results: list[ProspectProductResult] = []
        product_to_cat = {}
        for cat, cat_products in categories.items():
            for p in cat_products:
                product_to_cat[id(p)] = cat

        for product in products:
            if product.price <= 0:
                results.append(
                    ProspectProductResult(
                        name=product.name,
                        sku=product.sku,
                        your_price=product.price,
                        gap_type="no_data",
                    )
                )
                continue

            cat = product_to_cat.get(id(product), "other")
            benchmark = cat_avgs.get(cat, overall_avg)
            cat_size = len(categories.get(cat, []))

            # If category has < 3 products, fall back to overall average
            if cat_size < 3:
                benchmark = overall_avg

            # Calculate gap
            if benchmark > 0:
                gap_amount = product.price - benchmark
                gap_percent = (gap_amount / benchmark * HUNDRED).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
                abs_ratio = abs(gap_amount) / benchmark

                if abs_ratio <= ALIGNMENT_THRESHOLD:
                    gap_type = "aligned"
                elif gap_amount > 0:
                    gap_type = "overpriced"
                else:
                    gap_type = "underpriced"
            else:
                gap_percent = ZERO
                gap_type = "no_data"

            results.append(
                ProspectProductResult(
                    name=product.name,
                    sku=product.sku,
                    your_price=product.price,
                    market_avg_price=benchmark.quantize(Decimal("0.01")),
                    gap_percent=gap_percent,
                    gap_type=gap_type,
                    competitor_count=cat_size - 1 if cat_size > 1 else 0,
                )
            )

        return results

    def _categorize_products(self, products: list[ProspectProductRow]) -> dict[str, list[ProspectProductRow]]:
        """
        Simple keyword-based categorization.
        Groups products that share significant words in their names.
        """
        # Common stop words to ignore
        stop_words = {
            "the",
            "a",
            "an",
            "and",
            "or",
            "for",
            "in",
            "on",
            "with",
            "to",
            "of",
            "by",
            "at",
            "is",
            "it",
            "as",
            "be",
            "set",
            "size",
            "color",
            "new",
            "free",
            "sale",
            "pack",
            "box",
        }

        # Extract significant words per product
        def extract_keywords(name: str) -> set:
            words = re.findall(r"[a-z]+", name.lower())
            return {w for w in words if len(w) > 2 and w not in stop_words}

        product_keywords = [(p, extract_keywords(p.name)) for p in products]

        # Simple approach: group by the most common keyword in each product name
        categories: dict[str, list[ProspectProductRow]] = {}

        for product, keywords in product_keywords:
            if not keywords:
                categories.setdefault("other", []).append(product)
                continue

            # Use the first significant keyword as category
            # (simple but effective for most e-commerce catalogs)
            primary = sorted(keywords)[0]
            categories.setdefault(primary, []).append(product)

        return categories

    def _estimate_monthly_impact(self, results: list[ProspectProductResult]) -> Decimal:
        """
        Estimate monthly revenue impact from pricing gaps.
        Conservative: only counts overpriced products.
        """
        return sum((lost_revenue_a_month(r) for r in results), ZERO)
