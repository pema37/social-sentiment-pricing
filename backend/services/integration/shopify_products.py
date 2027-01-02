# services/integration/shopify_products.py

"""

Shopify Products Mixin - Product fetching and parsing.

All product data fetched via Shopify GraphQL Admin API 2025-10 —
REST /products.json is NOT used here.

Methods:
  - fetch_products: Paginated product listing (cursor-based)
  - fetch_product_cursors: Lightweight cursor enumeration for parallel dispatch
    (the complete list, or ProductCursorEnumerationError)
  - fetch_single_product: Single product by numeric ID
  - fetch_costs: What variants cost the merchant, by numeric ID
  - _products_page: Read a products answer (an unreadable one is an error, not an empty page)
  - _empty_first_page_error: productsCount check of an empty first page
  - _with_all_variants: Read a listed product on its own when it has more variants than a list gives
  - _parse_graphql_product: Parse GraphQL node → ExternalProduct
  - _image_urls: The image URLs of a product's media

Uses from ShopifyService (via self):
  - _graphql(), _graphql_url(), _get_shop_domain(), _auth_headers()
  - _gid(), _numeric_id(), _parse_datetime()
  - retry_config

FIXED (2026-12-11): BUG-467. fetch_product_cursors stopped at the first page it could not
read (a GraphQL error, an HTTP error status, no answer, an open circuit breaker, an answer
without a usable product list) and returned the cursors collected so far. The parallel sync
then synced those chunks only and reported success: the products of the pages never read
were neither imported nor updated. It now returns the complete list or raises
ProductCursorEnumerationError, also for a cursor an earlier page already returned (pages
that would repeat without end) and for more than MAX_CURSOR_PAGES pages. Its reason tells
an answer that cannot be read (unusable_answer, _graphql's BUG-471 messages included) from
a request that was never sent (request_failed, circuit_open).

FIXED (2026-12-11): BUG-468. ProductFields asked for Product.bodyHtml and Product.images,
deprecated in 2026-01 (the version that answers this app's 2025-10 requests) and already in
2025-10, where Shopify says to use descriptionHtml and media instead. It now asks for those;
ExternalProduct gets the same description and image URLs.

2026-12-11 (R4): fetch_products and fetch_product_cursors send the cursor to start after as
the GraphQL variable $after, as Shopify's pagination guide does; it was written into the
query text between quotes, as it came. Nothing else changed: each query's requested cost is
far below Shopify's 1,000-point limit for one query (see _PRODUCT_FIELDS), so a page is one
request, as before.

FIXED (2026-12-24): BUG-656. A product can have 2,048 variants, and a list of products gives 250
of each: the variants after them were never read, so they got no link and no price change.
fetch_single_product now asks for all of them, which Shopify allows for a single product only,
and fetch_products reads a product with more than 250 in that way (_with_all_variants), or fails.

Place at: backend/services/integration/shopify_products.py
"""

import json
import logging
from collections.abc import Collection

import httpx

from .circuit_breaker import CircuitOpenError
from .exceptions import ProductFetchError
from .http_client import RetryableClient
from .schemas import (
    ExternalProduct,
    ExternalProductVariant,
    ItemCost,
    ProductSyncResult,
    StoreItem,
)
from .shopify_orders import documented_error_codes

logger = logging.getLogger(__name__)

# ProductSyncResult.error of fetch_products for an answer with no product list it can read
# (a sync shows it after "Failed to fetch products: ").
ERROR_NO_PRODUCT_LIST = "Shopify's answer has no product list (the products field is missing or null)"
ERROR_MALFORMED_PRODUCT_LIST = "Shopify's answer has a product list this app cannot read"
ERROR_NO_NEXT_CURSOR = "Shopify reported more products but no cursor to continue from"
ERROR_MALFORMED_VARIANTS = "Shopify's answer has a list of a product's variants this app cannot read"
# ...and for the other failures (R8-G, 2026-12-16). It used to be str(e): Shopify's own error
# messages, an httpx error's text, a value from the answer. The sync stores the error on the
# integration (shown on its card) and on the sync's log (the sync history): fixed texts only.
ERROR_THROTTLED = "Shopify is limiting the app's requests to the store for now; try again in a few minutes"
ERROR_SHOPIFY_REFUSED = "Shopify answered the products query with an error"
ERROR_UNREACHABLE = "Could not reach Shopify"
ERROR_UNREADABLE_ANSWER = "Shopify's answer could not be read"
# extensions.code of a throttled request (shopify_service.THROTTLED_ERROR_CODE; matched as text,
# as the prefixes below: shopify_service imports this module).
_THROTTLED_CODE = "THROTTLED"

# How many variants fetch_costs asks for at once: as many ids as Shopify takes. The query costs 2 points, for one
# variant as for 250 (Shopify's calculator, 2026-12-31).
COSTS_PER_REQUEST = 250

# How many variants the queries below ask for: the most Shopify gives with each product of a list, and
# with a product asked for on its own, which is as many as a product can have (BUG-656).
VARIANTS_PER_PRODUCT = 250
ALL_VARIANTS = 2_048


class _UnusableProductListError(ValueError):
    """Shopify's answer has no product list, or no list of a product's variants, that can be read."""


class ProductCursorEnumerationError(RuntimeError):
    """
    fetch_product_cursors could not list the cursor of every page of products (BUG-467).

    Raised instead of returning the cursors read so far: the sync dispatches one chunk per
    cursor, so a partial list synced part of the store and reported success; the products
    of the pages it never read were neither imported nor updated.

    `reason` names the case (one of the constants below; "" when raised with a message
    only), `pages_read` the pages read before the one that failed. The message says the
    same in words: the case and the page. It never contains the access token, nor any text
    of Shopify's answer (2026-12-23).
    """

    GRAPHQL_ERROR = "graphql_error"  # Shopify answered with errors, THROTTLED included (ShopifyService._graphql)
    HTTP_ERROR = "http_error"  # an HTTP error status, after the client's retries
    CONNECTION_ERROR = "connection_error"  # no answer that could be read: connection, timeout, protocol
    CIRCUIT_OPEN = "circuit_open"  # the store's circuit breaker is open: nothing was sent
    REQUEST_FAILED = "request_failed"  # the store's address refused (nothing was sent), or any other ValueError
    UNUSABLE_ANSWER = "unusable_answer"  # an answer that cannot be read: not JSON, not an object, no product list
    CURSOR_LOOP = "cursor_loop"  # a cursor an earlier page already returned
    TOO_MANY_PAGES = "too_many_pages"  # more than MAX_CURSOR_PAGES pages

    def __init__(self, message: str, *, reason: str = "", pages_read: int = 0) -> None:
        super().__init__(message)
        self.reason = reason
        self.pages_read = pages_read


# ShopifyService._graphql raises ValueError(f"GraphQL error: {messages}") for an answer with errors
# (ShopifyThrottledError for THROTTLED, and GRAPHQL_ERRORS_UNREADABLE, start the same way)...
_GRAPHQL_ERROR_PREFIX = "GraphQL error"
# ... and a ValueError whose message starts so for an answer it cannot read: not a JSON object,
# or data that is not an object (GRAPHQL_ANSWER_NOT_AN_OBJECT, GRAPHQL_DATA_NOT_AN_OBJECT;
# BUG-471). Matched as text, as the prefix above: shopify_service imports this module.
_GRAPHQL_ANSWER_UNREADABLE_PREFIX = "GraphQL answer cannot be read"


def _fixed_message(exc: Exception) -> str | None:
    """The fixed MESSAGE of an error whose class has one (StoreUrlNotAllowedError, ...) and that was raised with it."""
    fixed = getattr(type(exc), "MESSAGE", None)
    return fixed if isinstance(fixed, str) and str(exc) == fixed else None


def _fetch_failure_text(exc: Exception) -> str:
    """
    ProductSyncResult.error of fetch_products for a page it could not fetch: a fixed text,
    never the exception's (R8-G). The fixed texts other code compares with pass as they are:
    the ERROR_* texts of an unusable product list, the fixed MESSAGE of the errors that have
    one (StoreUrlNotAllowedError, ShopLookupFailedError, StoreAnswerRefusedError), and
    _graphql's own texts for an answer it cannot read (GRAPHQL_ANSWER_NOT_AN_OBJECT, ...).
    """
    if isinstance(exc, _UnusableProductListError):
        return str(exc)
    fixed = _fixed_message(exc)
    if fixed is not None:
        return fixed
    if isinstance(exc, httpx.RequestError):
        return ERROR_UNREACHABLE
    codes = getattr(exc, "codes", None)  # ShopifyGraphQLError: Shopify answered with errors
    if isinstance(codes, tuple):
        return ERROR_THROTTLED if _THROTTLED_CODE in codes else ERROR_SHOPIFY_REFUSED
    if str(exc).startswith(_GRAPHQL_ERROR_PREFIX):  # the same, raised as a plain ValueError
        return ERROR_SHOPIFY_REFUSED
    if type(exc) is ValueError and str(exc).startswith(_GRAPHQL_ANSWER_UNREADABLE_PREFIX):
        return str(exc)
    # json.JSONDecodeError (not JSON), a value of the answer this app cannot read (a price
    # that is not a number), or any other ValueError.
    return ERROR_UNREADABLE_ANSWER


def _has_more_variants(product: object) -> bool | None:
    """Whether Shopify says that a product has more variants than this answer holds; None when it does not say."""
    variants = product.get("variants") if isinstance(product, dict) else None
    page_info = variants.get("pageInfo") if isinstance(variants, dict) else None
    more = page_info.get("hasNextPage") if isinstance(page_info, dict) else None
    return more if isinstance(more, bool) else None


class ShopifyProductsMixin:
    """Product fetching and parsing for ShopifyService."""

    # No deprecated Product field (BUG-468): descriptionHtml for bodyHtml, media for images,
    # as Shopify's deprecation notes say (2025-10, 2026-01 and later). media asks for images
    # only, sorted as images were (both default to POSITION), so the first 10 are the first
    # 10 images, as before. MediaImage.image is null until the image is ready; other media
    # types match no fragment and come back as empty nodes (see _image_urls).
    #
    # Requested cost (Shopify refuses a query whose requested cost is over 1,000 points before
    # it runs it: shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits, "Single query
    # limit"). On 2026-01, the version that answers this app's 2025-10 requests, as Shopify's
    # cost calculator answered on 2026-12-24: 28 points for one product with all its variants
    # (_SINGLE_PRODUCT_QUERY), and products(first: n), with the shop's currency, 3 + m(n) x 24
    # with m(n) = max(1, floor(2 ln n)): 27 for 1, 171 for 50, 219 for 100, 267 for 250, the
    # largest page. A connection is not 2 + first x its node (2 + 100 x 275 = 27,502 for a
    # page of 100): the rate-limits page's own examples cost 9, 90 and 376 where that reading
    # gives 52, 5,752 and 76,752 (tests/integration_security/graphql_cost.py and
    # test_shopify_query_cost.py check every request of this module against the limit).
    _PRODUCT_FIELDS = """
        fragment ProductFields on Product {
            id
            title
            descriptionHtml
            vendor
            productType
            tags
            status
            createdAt
            updatedAt
            media(first: 10, query: "media_type:IMAGE") {
                edges { node { ... on MediaImage { image { url } } } }
            }
            variants(first: 250) {
                edges {
                    node {
                        id
                        title
                        price
                        sku
                        compareAtPrice
                        inventoryQuantity
                    }
                }
                pageInfo { hasNextPage }
            }
        }
    """

    # One product, with all its variants: Shopify gives more than 250 only here ("If querying a single product
    # at the root, you can fetch up to 2048 variants").
    _SINGLE_PRODUCT_QUERY = (
        _PRODUCT_FIELDS.replace(f"variants(first: {VARIANTS_PER_PRODUCT})", f"variants(first: {ALL_VARIANTS})")
        + """
        query FetchProduct($id: ID!) {
            product(id: $id) { ...ProductFields }
        }
    """
    )

    # What the merchant pays for one: "Cost per item" on the variant's page in Shopify's admin. The scopes of
    # the app allow it (read_products or read_inventory).
    _COSTS_QUERY = """
        query VariantCosts($ids: [ID!]!) {
            nodes(ids: $ids) {
                ... on ProductVariant {
                    id
                    inventoryItem { unitCost { amount currencyCode } }
                }
            }
        }
    """

    # No query argument, like the products queries below: both select the same products,
    # so the count describes what an empty first page left out.
    _PRODUCTS_COUNT_QUERY = """
        query CountProducts {
            productsCount {
                count
                precision
            }
        }
    """

    async def fetch_products(
        self,
        store_url: str,
        access_token: str,
        cursor: str | None = None,
        limit: int = 50,
    ) -> ProductSyncResult:
        """
        Fetch one page of products (cursor-based pagination).

        An answer without a product list that can be read is a failed fetch, never an empty
        page (BUG-460): a missing "products" field used to read as a store with no products,
        and a null one raised AttributeError. A first page (no cursor) with no products
        costs one productsCount query, so that a store that reports products fails the
        fetch instead of reading as empty (see _empty_first_page_error). A product with more
        than 250 variants costs a query of its own.
        """
        shop_domain = self._get_shop_domain(store_url)
        safe_limit = min(limit, 250)

        # The cursor is a variable, never query text: without one (the first page) the
        # variable is not sent, and Shopify ignores the after argument.
        query = f"""
            {self._PRODUCT_FIELDS}
            query FetchProducts($after: String) {{
                shop {{ currencyCode }}
                products(first: {safe_limit}, after: $after) {{
                    edges {{
                        node {{ ...ProductFields }}
                        cursor
                    }}
                    pageInfo {{ hasNextPage }}
                }}
            }}
        """
        variables = {"after": cursor} if cursor else None
        try:
            async with RetryableClient(store_url, "shopify", self.retry_config, 30.0) as rc:
                data = await self._graphql(rc, shop_domain, access_token, query, variables)
                edges, next_cursor = self._products_page(data)
                if not edges and not cursor:
                    error = await self._empty_first_page_error(rc, shop_domain, access_token)
                    if error:
                        logger.warning("fetch_products for shop=%s: %s", shop_domain, error)
                        return ProductSyncResult(success=False, error=error)

                if not all(isinstance(edge.get("node"), dict) for edge in edges):
                    raise _UnusableProductListError(ERROR_MALFORMED_PRODUCT_LIST)
                nodes = [await self._with_all_variants(rc, shop_domain, access_token, edge["node"]) for edge in edges]

            products = [self._parse_graphql_product(node) for node in nodes]
            shop = data.get("shop")
            for product in products:
                product.currency = shop.get("currencyCode") if isinstance(shop, dict) else None

            return ProductSyncResult(
                success=True,
                products=products,
                has_more=next_cursor is not None,
                next_cursor=next_cursor,
            )
        except _UnusableProductListError as e:
            logger.warning("fetch_products for shop=%s: %s", shop_domain, e)
            return ProductSyncResult(success=False, error=str(e))
        except CircuitOpenError:
            return ProductSyncResult(success=False, error="Service temporarily unavailable")
        except httpx.HTTPStatusError as e:
            error_map = {401: "Unauthorized", 429: "Rate limited"}
            return ProductSyncResult(
                success=False,
                error=error_map.get(e.response.status_code, f"HTTP {e.response.status_code}"),
            )
        except (httpx.RequestError, ValueError) as e:
            # The type only: the text can be Shopify's messages, or a value from its answer.
            logger.warning("fetch_products for shop=%s failed (%s)", shop_domain, type(e).__name__)
            return ProductSyncResult(success=False, error=_fetch_failure_text(e))

    @staticmethod
    def _products_page(data: object) -> tuple[list[dict], str | None]:
        """
        The edges of a products query answer, and the cursor to continue from when Shopify
        reports a next page (None on the last page).

        Raises _UnusableProductListError when the answer has no product list that can be
        read: no "products" object, no list of edge objects, no boolean pageInfo.hasNextPage,
        or a next page without a cursor. Shopify's schema makes every one of them non-null,
        so such an answer is not an empty store. Read as one, it gave an empty page, or more
        pages after no cursor, which sent a sync back to the first page again and again.
        """
        products = data.get("products") if isinstance(data, dict) else None
        if products is None:
            raise _UnusableProductListError(ERROR_NO_PRODUCT_LIST)
        if not isinstance(products, dict):
            raise _UnusableProductListError(ERROR_MALFORMED_PRODUCT_LIST)
        edges = products.get("edges")
        page_info = products.get("pageInfo")
        has_next_page = page_info.get("hasNextPage") if isinstance(page_info, dict) else None
        if (
            not isinstance(edges, list)
            or not all(isinstance(edge, dict) for edge in edges)
            or not isinstance(has_next_page, bool)
        ):
            raise _UnusableProductListError(ERROR_MALFORMED_PRODUCT_LIST)
        if not has_next_page:
            return edges, None
        next_cursor = edges[-1].get("cursor") if edges else None
        if not isinstance(next_cursor, str) or not next_cursor:
            raise _UnusableProductListError(ERROR_NO_NEXT_CURSOR)
        return edges, next_cursor

    async def _with_all_variants(self, rc: RetryableClient, shop_domain: str, access_token: str, node: dict) -> dict:
        """
        The product `node` of a list, with all its variants (BUG-656): read on its own when it has more than
        the list gives. One answer, not pages of 250: a variant moved or deleted between two pages shifts
        others over their edge, and a sync would turn the links of those off.

        A query that fails, or whose answer has no variants that can be read, raises what fails the fetch.
        """
        if not _has_more_variants(node):
            return node
        data = await self._graphql(rc, shop_domain, access_token, self._SINGLE_PRODUCT_QUERY, {"id": node.get("id")})
        product = data.get("product")
        if _has_more_variants(product) is None or not product["variants"].get("edges"):
            raise _UnusableProductListError(ERROR_MALFORMED_VARIANTS)
        return product

    async def _empty_first_page_error(self, rc: RetryableClient, shop_domain: str, access_token: str) -> str | None:
        """
        After a first page with no products: the error for the fetch when the store reports
        products, else None.

        One productsCount query. A count of 0 confirms the empty store. A count that cannot
        be had (the query fails, or its answer holds no count) is logged and the empty page
        stands, as it did before this check: the check only adds a failure when Shopify
        itself reports products, and a full sync still refuses to unlink products on an
        empty fetch (SyncService._sync_products, ProductSyncHandler.sync_all_products).
        """
        try:
            data = await self._graphql(rc, shop_domain, access_token, self._PRODUCTS_COUNT_QUERY)
        except (CircuitOpenError, httpx.HTTPStatusError, httpx.RequestError, ValueError) as e:
            logger.warning(
                "fetch_products for shop=%s: first page without products, and productsCount failed (%s); "
                "the empty page stands",
                shop_domain,
                type(e).__name__,  # not its text: it can be Shopify's messages (R8-G)
            )
            return None

        counted = data.get("productsCount") if isinstance(data, dict) else None
        count = counted.get("count") if isinstance(counted, dict) else None
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            logger.warning(
                "fetch_products for shop=%s: first page without products, and the productsCount answer "
                "holds no count; the empty page stands",
                shop_domain,
            )
            return None
        if count == 0:
            return None
        at_least = "at least " if counted.get("precision") == "AT_LEAST" else ""
        noun = "product" if count == 1 else "products"
        return f"The store reports {at_least}{count} {noun}, but the products query returned none"

    # The most pages fetch_product_cursors lists (BUG-467): a store with more fails the
    # enumeration instead of being read on. Generous on purpose: 10,000 pages are 1,000,000
    # products at the sync orchestrator's 100 per page (CHUNK_SIZE, workers/tasks/sync_tasks.py)
    # and 2,500,000 at the largest page, 250. The orchestrator queues one chunk task per page,
    # and its 270 s soft time limit ends its run long before that many requests, so the bound
    # never cuts short a sync that could finish. It is there so that the loop ends wherever it
    # runs: an answer that keeps reporting another page under a new cursor each time is not
    # caught by the check for cursors seen before.
    MAX_CURSOR_PAGES = 10_000

    async def fetch_product_cursors(
        self,
        store_url: str,
        access_token: str,
        page_size: int = 100,
        *,
        product_ids: set[str] | None = None,
        skus: set[str] | None = None,
    ) -> list[str | None]:
        """
        Enumerate all page-boundary cursors for parallel chunk dispatch.

        Makes a lightweight pass through all products fetching only cursors, ids and one SKU each
        (no full product data). Returns one cursor per chunk where each cursor
        is the starting point for that chunk:
          [None, cursor_after_page1, cursor_after_page2, ...]

        The first entry is always None (start from beginning).

        product_ids (BUG-655): a set that gets the id of every product of the store, once the
        whole list has been read. It says which linked products the store no longer has, so it
        stays empty when a product came without an id.

        skus (BUG-676): the same for the SKU of each product's first variant, by which a sync knows
        the merchant's product. A product without one leaves no gap in it.

        The complete list, or ProductCursorEnumerationError: never the cursors read so far
        (BUG-467). Raised for a GraphQL error, an HTTP error status (after the client's
        retries), no answer, an open circuit breaker, a request the client refused to send
        (StoreUrlNotAllowedError) or any other ValueError, an answer that cannot be read (not
        JSON, not a JSON object, data that is not an object, or no product list that can be
        read: _products_page), a cursor an earlier page already returned, and a store with
        more than MAX_CURSOR_PAGES pages; each is logged once, with the shop. Any other
        exception propagates as it is.
        """
        shop_domain = self._get_shop_domain(store_url)
        safe_size = min(page_size, 250)

        cursors: list[str | None] = [None]  # First chunk always starts at None
        returned_by: dict[str, int] = {}  # each cursor listed -> the page that returned it
        listed: list[str] = []  # the id of each product
        first_skus: set[str] = set()
        current_cursor: str | None = None

        # The same text for every page: the cursor is the variable $after (as in fetch_products).
        query = f"""
            query ProductCursors($after: String) {{
                products(first: {safe_size}, after: $after) {{
                    edges {{ cursor node {{ id variants(first: 1) {{ nodes {{ sku }} }} }} }}
                    pageInfo {{ hasNextPage }}
                }}
            }}
        """
        while True:
            page = len(cursors)  # the page this request reads: one more than the pages read
            variables = {"after": current_cursor} if current_cursor else None
            try:
                async with RetryableClient(store_url, "shopify", self.retry_config, 30.0) as rc:
                    data = await self._graphql(rc, shop_domain, access_token, query, variables)
                edges, next_cursor = self._products_page(data)
            except (CircuitOpenError, httpx.HTTPStatusError, httpx.RequestError, ValueError) as exc:
                reason, detail = self._cursor_page_failure(exc)
                raise self._cursor_enumeration_error(shop_domain, page, reason, detail) from exc

            listed += (self._listed_id(edge) for edge in edges)
            first_skus.update(self._listed_sku(edge) for edge in edges)
            if next_cursor is None:
                if product_ids is not None and all(listed):
                    product_ids.update(listed)
                if skus is not None:
                    skus.update(first_skus - {""})
                return cursors
            if next_cursor in returned_by:
                raise self._cursor_enumeration_error(
                    shop_domain,
                    page,
                    ProductCursorEnumerationError.CURSOR_LOOP,
                    f"Shopify returned a cursor that page {returned_by[next_cursor]} had already returned, "
                    "so the pages would repeat without end",
                )
            if page >= self.MAX_CURSOR_PAGES:
                raise self._cursor_enumeration_error(
                    shop_domain,
                    page,
                    ProductCursorEnumerationError.TOO_MANY_PAGES,
                    f"the store has more than {self.MAX_CURSOR_PAGES} pages of {safe_size} products",
                    pages_read=page,
                )
            returned_by[next_cursor] = page
            cursors.append(next_cursor)
            current_cursor = next_cursor

    def _listed_id(self, edge: dict) -> str:
        """The numeric id of a listed product, "" when it came without one."""
        node = edge.get("node")
        gid = node.get("id") if isinstance(node, dict) else None
        return self._numeric_id(gid) if isinstance(gid, str) else ""

    @staticmethod
    def _listed_sku(edge: dict) -> str:
        """The SKU of a listed product's first variant, "" when it came without one."""
        node = edge.get("node")
        variants = node.get("variants") if isinstance(node, dict) else None
        nodes = variants.get("nodes") if isinstance(variants, dict) else None
        first = nodes[0] if isinstance(nodes, list) and nodes else None
        sku = first.get("sku") if isinstance(first, dict) else None
        return sku if isinstance(sku, str) else ""

    @staticmethod
    def _cursor_page_failure(exc: Exception) -> tuple[str, str]:
        """
        For a cursor page that could not be read: the ProductCursorEnumerationError reason,
        and what happened in words. They are raised and logged, so they are fixed texts, with
        the exception's class, the HTTP status or the documented codes of Shopify's GraphQL
        errors: never an exception's text (BUG-475). Until 2026-12-23 they quoted the
        messages of a GraphQL error, with the access token replaced.
        """
        error = ProductCursorEnumerationError
        if isinstance(exc, _UnusableProductListError):
            return error.UNUSABLE_ANSWER, str(exc)
        if isinstance(exc, CircuitOpenError):
            return (
                error.CIRCUIT_OPEN,
                "Service temporarily unavailable (the store's circuit breaker is open); nothing was sent",
            )
        if isinstance(exc, httpx.HTTPStatusError):
            return error.HTTP_ERROR, f"Shopify answered HTTP {exc.response.status_code}"
        if isinstance(exc, httpx.RequestError):
            # The class says what failed; its text is left out (it may be the remote's).
            return error.CONNECTION_ERROR, f"the request to Shopify failed ({type(exc).__name__})"
        if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):  # from response.json() in _graphql
            return error.UNUSABLE_ANSWER, "Shopify's answer is not JSON"
        if str(exc).startswith(_GRAPHQL_ERROR_PREFIX):
            what = _fetch_failure_text(exc)
            # The codes say which error (ACCESS_DENIED, MAX_COST_EXCEEDED, ...); a stand-in has none.
            named = f" ({documented_error_codes(exc)})" if isinstance(getattr(exc, "codes", None), tuple) else ""
            return error.GRAPHQL_ERROR, what + named
        if str(exc).startswith(_GRAPHQL_ANSWER_UNREADABLE_PREFIX):  # sent and answered, but not readable (BUG-471)
            return error.UNUSABLE_ANSWER, _fetch_failure_text(exc)
        # Any other ValueError: StoreUrlNotAllowedError (the client refused the store's address,
        # nothing was sent), or one that no request to Shopify is known to raise.
        return error.REQUEST_FAILED, _fixed_message(exc) or f"the request to Shopify failed ({type(exc).__name__})"

    @staticmethod
    def _cursor_enumeration_error(
        shop_domain: str, page: int, reason: str, detail: str, *, pages_read: int | None = None
    ) -> ProductCursorEnumerationError:
        """
        The error that ends the enumeration at `page` (pages_read: the pages before it,
        unless given), logged here once with the shop.
        """
        message = f"Shopify product pages could not be listed (page {page}): {detail}"
        logger.warning("fetch_product_cursors for shop=%s: %s", shop_domain, message)
        return ProductCursorEnumerationError(
            message, reason=reason, pages_read=page - 1 if pages_read is None else pages_read
        )

    async def fetch_single_product(
        self,
        store_url: str,
        access_token: str,
        external_product_id: str,
        *,
        raise_on_failure: bool = False,
    ) -> ExternalProduct | None:
        """Fetch one product, with all its variants, by numeric ID (raise_on_failure: see EcommerceService)."""
        shop_domain = self._get_shop_domain(store_url)
        gid = self._gid("Product", external_product_id)

        try:
            async with RetryableClient(store_url, "shopify", self.retry_config, 10.0) as rc:
                data = await self._graphql(rc, shop_domain, access_token, self._SINGLE_PRODUCT_QUERY, {"id": gid})
            node = data.get("product")
            return self._parse_graphql_product(node) if node else None
        except (httpx.HTTPStatusError, httpx.RequestError, ValueError) as exc:
            if raise_on_failure:
                raise ProductFetchError(exc) from exc
            return None

    async def fetch_costs(
        self, store_url: str, access_token: str, items: Collection[StoreItem]
    ) -> dict[StoreItem, ItemCost]:
        """The "Cost per item" of these variants (see EcommerceService). An item without a variant has none."""
        shop_domain = self._get_shop_domain(store_url)
        item_of = {self._gid("ProductVariant", item[1]): item for item in items if item[1]}
        gids = list(item_of)
        costs: dict[StoreItem, ItemCost] = {}
        async with RetryableClient(store_url, "shopify", self.retry_config, 30.0) as rc:
            for start in range(0, len(gids), COSTS_PER_REQUEST):
                asked = {"ids": gids[start : start + COSTS_PER_REQUEST]}
                nodes = (await self._graphql(rc, shop_domain, access_token, self._COSTS_QUERY, asked)).get("nodes")
                for variant in nodes if isinstance(nodes, list) else []:
                    item = item_of.get(variant.get("id")) if isinstance(variant, dict) else None  # null: it is gone
                    if item and (cost := self._unit_cost(variant)):
                        costs[item] = cost
        return costs

    @staticmethod
    def _unit_cost(variant: dict) -> ItemCost | None:
        """Its inventoryItem.unitCost, which is null until the merchant notes one."""
        inventory_item = variant.get("inventoryItem")
        cost = inventory_item.get("unitCost") if isinstance(inventory_item, dict) else None
        return ItemCost.noted(cost.get("amount"), cost.get("currencyCode")) if isinstance(cost, dict) else None

    def _parse_graphql_product(self, node: dict) -> ExternalProduct:
        """
        Parse a GraphQL product node into ExternalProduct.

        GraphQL returns:
          - IDs as GIDs (gid://shopify/Product/123) → we extract numeric
          - variants/media as edges[] → we flatten (media: the image URLs, _image_urls)
          - the description as descriptionHtml (bodyHtml is deprecated, BUG-468)
          - tags as list of strings → direct use
          - prices as strings → we convert to float
        """
        # Parse variants
        variant_edges = node.get("variants", {}).get("edges", [])
        variants = [
            ExternalProductVariant(
                id=self._numeric_id(v["node"]["id"]),
                title=v["node"].get("title", ""),
                price=float(v["node"]["price"]) if v["node"].get("price") else 0,
                sku=v["node"].get("sku"),
                inventory_quantity=v["node"].get("inventoryQuantity"),
                compare_at_price=(float(v["node"]["compareAtPrice"]) if v["node"].get("compareAtPrice") else None),
            )
            for v in variant_edges
        ]

        # Images: the product's media, images only (see _PRODUCT_FIELDS)
        images = self._image_urls(node.get("media"))

        # Tags: GraphQL returns a list, REST returned comma-separated string
        tags = node.get("tags", [])
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]

        return ExternalProduct(
            id=self._numeric_id(node.get("id", "")),
            title=node.get("title", ""),
            price=variants[0].price if variants else None,
            compare_at_price=variants[0].compare_at_price if variants else None,
            sku=variants[0].sku if variants else None,
            description=node.get("descriptionHtml", ""),
            inventory_quantity=variants[0].inventory_quantity if variants else None,
            product_type=node.get("productType", ""),
            vendor=node.get("vendor", ""),
            tags=tags,
            images=images,
            variants=variants,
            created_at=self._parse_datetime(node.get("createdAt")),
            updated_at=self._parse_datetime(node.get("updatedAt")),
            variants_complete=_has_more_variants(node) is False,
        )

    @staticmethod
    def _image_urls(media: object) -> list[str]:
        """
        The image URLs in a product's media connection, in its order (ProductFields asks
        for images only). A node without an image URL gives none: a medium of another type
        (it matches no fragment and comes back empty) and an image that is not ready yet
        (MediaImage.image is null until then).
        """
        edges = media.get("edges") if isinstance(media, dict) else None
        urls: list[str] = []
        for edge in edges if isinstance(edges, list) else []:
            medium = edge.get("node") if isinstance(edge, dict) else None
            image = medium.get("image") if isinstance(medium, dict) else None
            url = image.get("url") if isinstance(image, dict) else None
            if isinstance(url, str) and url:
                urls.append(url)
        return urls
