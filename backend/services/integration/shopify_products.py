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
  - _products_page: Read a products answer (an unreadable one is an error, not an empty page)
  - _empty_first_page_error: productsCount check of an empty first page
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

Place at: backend/services/integration/shopify_products.py
"""

import json
import logging

import httpx

from .circuit_breaker import CircuitOpenError
from .http_client import RetryableClient
from .schemas import (
    ExternalProduct,
    ExternalProductVariant,
    ProductSyncResult,
)

logger = logging.getLogger(__name__)

# ProductSyncResult.error of fetch_products for an answer with no product list it can read
# (a sync shows it after "Failed to fetch products: ").
ERROR_NO_PRODUCT_LIST = "Shopify's answer has no product list (the products field is missing or null)"
ERROR_MALFORMED_PRODUCT_LIST = "Shopify's answer has a product list this app cannot read"
ERROR_NO_NEXT_CURSOR = "Shopify reported more products but no cursor to continue from"


class _UnusableProductListError(ValueError):
    """Shopify's answer to a products query has no product list that can be read."""


class ProductCursorEnumerationError(RuntimeError):
    """
    fetch_product_cursors could not list the cursor of every page of products (BUG-467).

    Raised instead of returning the cursors read so far: the sync dispatches one chunk per
    cursor, so a partial list synced part of the store and reported success; the products
    of the pages it never read were neither imported nor updated.

    `reason` names the case (one of the constants below; "" when raised with a message
    only), `pages_read` the pages read before the one that failed. The message says the
    same in words: the case and the page. It never contains the access token.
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
# The most characters of text from an answer or an exception that a ProductCursorEnumerationError carries.
_REMOTE_TEXT_LIMIT = 300


def _remote_text(text: str, access_token: str) -> str:
    """
    Text that came from Shopify's answer or from an exception, fit for a message that is
    logged, stored on the integration and shown: the access token replaced (should the text
    ever repeat it), control characters and runs of white space made single spaces, at most
    _REMOTE_TEXT_LIMIT characters.
    """
    if access_token:
        text = text.replace(access_token, "[redacted]")
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    if len(text) > _REMOTE_TEXT_LIMIT:
        text = text[: _REMOTE_TEXT_LIMIT - 3] + "..."
    return text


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
    # cost calculator answered on 2026-12-11: 22 points for one product of this fragment
    # (fetch_single_product), and products(first: n) of it 2 + m(n) x 22 with
    # m(n) = max(1, floor(2 ln n)): 24 for 1, 156 for 50, 200 for 100, 244 for 250, the
    # largest page. A connection is not 2 + first x its node (2 + 100 x 125 = 12,502 for a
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
            variants(first: 100) {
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
        fetch instead of reading as empty (see _empty_first_page_error).
        """
        shop_domain = self._get_shop_domain(store_url)
        safe_limit = min(limit, 250)

        # The cursor is a variable, never query text: without one (the first page) the
        # variable is not sent, and Shopify ignores the after argument.
        query = f"""
            {self._PRODUCT_FIELDS}
            query FetchProducts($after: String) {{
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
            products = [self._parse_graphql_product(edge["node"]) for edge in edges]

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
            return ProductSyncResult(success=False, error=str(e))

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
                e,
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
    ) -> list[str | None]:
        """
        Enumerate all page-boundary cursors for parallel chunk dispatch.

        Makes a lightweight pass through all products fetching only cursor values
        (no full product data). Returns one cursor per chunk where each cursor
        is the starting point for that chunk:
          [None, cursor_after_page1, cursor_after_page2, ...]

        The first entry is always None (start from beginning).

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
        current_cursor: str | None = None

        # The same text for every page: the cursor is the variable $after (as in fetch_products).
        query = f"""
            query ProductCursors($after: String) {{
                products(first: {safe_size}, after: $after) {{
                    edges {{ cursor }}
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
                _edges, next_cursor = self._products_page(data)
            except (CircuitOpenError, httpx.HTTPStatusError, httpx.RequestError, ValueError) as exc:
                reason, detail = self._cursor_page_failure(exc, access_token)
                raise self._cursor_enumeration_error(shop_domain, page, reason, detail) from exc

            if next_cursor is None:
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

    @staticmethod
    def _cursor_page_failure(exc: Exception, access_token: str) -> tuple[str, str]:
        """
        For a cursor page that could not be read: the ProductCursorEnumerationError reason,
        and what happened in words. The words never carry the access token (_remote_text).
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
        text = _remote_text(str(exc), access_token)
        if text.startswith(_GRAPHQL_ERROR_PREFIX):
            return error.GRAPHQL_ERROR, text
        if text.startswith(_GRAPHQL_ANSWER_UNREADABLE_PREFIX):  # sent and answered, but not readable (BUG-471)
            return error.UNUSABLE_ANSWER, text
        # Any other ValueError: StoreUrlNotAllowedError (the client refused the store's address,
        # nothing was sent), or one that no request to Shopify is known to raise.
        return error.REQUEST_FAILED, text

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
    ) -> ExternalProduct | None:
        """Fetch one product by numeric ID."""
        shop_domain = self._get_shop_domain(store_url)
        gid = self._gid("Product", external_product_id)

        query = f"""
            {self._PRODUCT_FIELDS}
            query FetchProduct($id: ID!) {{
                product(id: $id) {{ ...ProductFields }}
            }}
        """
        try:
            async with RetryableClient(store_url, "shopify", self.retry_config, 10.0) as rc:
                data = await self._graphql(rc, shop_domain, access_token, query, {"id": gid})
            node = data.get("product")
            return self._parse_graphql_product(node) if node else None
        except (httpx.HTTPStatusError, httpx.RequestError, ValueError):
            return None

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
