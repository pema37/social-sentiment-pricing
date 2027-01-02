# backend/services/integration/woocommerce_service.py

"""
WooCommerce Integration Service.

PATCHED (2025-01-07): Added price verification after push to detect
when WooCommerce silently rejects or modifies price updates.

PATCHED (2026-01-28): Bug #4 fix - fetch_products now includes all product
statuses by default (publish, draft, private, pending) to ensure complete sync.

SECURITY (2026-11-30): the store URL is whatever host a user typed, so
- every request goes through RetryableClient, which refuses a URL that is not a public
  http(s) address: its form before anything is sent (http_client.ensure_request_shape),
  its host's addresses on the one lookup whose answer the connection uses (since
  2026-12-01, http_client.store_api_client); the methods below answer that refusal with
  their usual failure result;
- nothing the remote host sent comes back as text: no status line, no response body,
  no exception message. Failures are reported with the fixed texts below.

FIXED (2026-12-23): BUG-640. register_webhooks sent no secret, so WooCommerce signed the
deliveries with a random one nobody here knew, and the webhook route refused every one of
them. It takes the secret now, and it uses the webhooks the store already has for the
integration's address again: before, connecting a store another time added three more.
A product in the store's trash, which the product list leaves out, is no product to the webhooks
either (is_in_trash).

FIXED (2026-12-24): BUG-1108. A variation's price is read at the variation's own address: the
product names its variations by id only, so the price before an update, and the check after it, took
the product's price, and an update of a variation counted as failed. When the check cannot read the
store, the store's answer to the update decides, as for Shopify (BUG-911).

ADDED (2026-12-24): BUG-666, fetch_products_by_id. The product list is read by page number, and a
product deleted meanwhile moves the ones behind it to other pages.

ADDED (2026-12-29): BUG-1120, may_write. A store was connected with keys that can only read, which
is what WooCommerce makes unless the merchant chooses otherwise, and took no price and no webhook.

FIXED: BUG-1155. A new price always went into regular_price. For an item on sale that changed the price
the shop crosses out, and comes back to after the sale, while it went on selling at the sale price, so
the update counted as failed. It changes the sale price now (_fields_to_charge), so the item is read
first, and nothing is written when it cannot be. And a sale price that the shop does not charge, before a
planned sale and after one that has ended, was read as the price (_prices_now).
"""

import base64
import hashlib
import hmac
import logging
from collections.abc import Collection, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation

import httpx
from celery.exceptions import SoftTimeLimitExceeded

from .base import EcommerceService
from .circuit_breaker import CircuitOpenError
from .exceptions import ProductFetchError
from .http_client import RetryableClient, StoreUrlNotAllowedError
from .retry import RetryConfig
from .schemas import (
    ConnectionStatus,
    ExternalProduct,
    ExternalProductVariant,
    ItemCost,
    OAuthResult,
    PriceUpdateRequest,
    PriceUpdateResponse,
    PriceUpdateResult,
    ProductSyncResult,
    StoreItem,
    WebhookRegistration,
)

logger = logging.getLogger(__name__)

# What callers get, what is stored in integrations.error_message and what merchants see
# when a store call fails. Fixed texts: see the SECURITY note above.
ERROR_URL_NOT_ALLOWED = "Store URL is not allowed. Check the store address."
ERROR_UNREACHABLE = "Could not reach the store"
ERROR_STORE_ERROR = "The store returned an error"
ERROR_UNEXPECTED_ANSWER = "The store returned an unexpected answer"
# fetch_products before any request (R8-G, 2026-12-16): it answered f"Invalid credentials: {e}",
# for a page cursor that is not a number too, with the cursor's value.
ERROR_CREDENTIALS_UNREADABLE = "The store's saved API keys could not be read. Reconnect the store."
ERROR_BAD_PAGE_CURSOR = "The sync asked for a page of products that does not exist. Run the sync again."
# The routes that take new keys: what the merchant reads when these may not write (may_write).
ERROR_KEYS_CANNOT_WRITE = (
    "These API keys can only read your store, so ActualPrice could not change a price. In WooCommerce, go to "
    "Settings → Advanced → REST API, add a key with the permission Read/Write, and enter that one here."
)

# update_price: the check after the update could not read the store.
_CHECK_FAILED_TEXT = "Verification error"

# A response that is not what the WooCommerce API sends: not JSON, not the expected
# structure, a price that is not a number.
_UNEXPECTED_ANSWER = (ValueError, TypeError, AttributeError, KeyError, IndexError)

# What one request about the store's webhooks can fail with. CircuitOpenError is not among
# them: the store is left alone for now, and the caller says so. Once a registration has begun to
# change them it is a failed topic too, for the ids of the topics before it (register_webhooks).
_WEBHOOK_FAILURES = (httpx.HTTPStatusError, httpx.RequestError, *_UNEXPECTED_ANSWER)


def _webhook_error_text(failure: Exception) -> str:
    """The fixed text for one of _WEBHOOK_FAILURES, or for CircuitOpenError."""
    if isinstance(failure, CircuitOpenError):
        return "Service temporarily unavailable"
    if isinstance(failure, StoreUrlNotAllowedError):  # a ValueError, so before the others
        return ERROR_URL_NOT_ALLOWED
    if isinstance(failure, httpx.HTTPStatusError):
        return ERROR_STORE_ERROR
    if isinstance(failure, httpx.RequestError):
        return ERROR_UNREACHABLE
    return ERROR_UNEXPECTED_ANSWER


def is_in_trash(product: dict) -> bool:
    """
    Whether a product, as WooCommerce answers or delivers it, is in the store's trash. The list a
    full sync reads leaves it out (every status but this one), so its link is turned off there; a
    request for the product itself still answers it, and a change of it is still delivered.
    """
    return product.get("status") == "trash"


def parse_credentials(stored: str) -> tuple[str, str]:
    """
    The consumer key and the consumer secret in what a WooCommerce integration stores
    (access_token_encrypted, decrypted): "<consumer_key>:<consumer_secret>".

    The one reader of that value, for every WooCommerce call and the product push. It is
    written by POST /woocommerce/connect and PATCH /integrations/{id}, in this form, and
    no code path has ever written another one (the product push used to look for
    "key|secret" and found it nowhere). Raises ValueError, with a fixed text that never
    contains the value, for anything else.
    """
    if not isinstance(stored, str) or ":" not in stored:
        raise ValueError("Expected 'consumer_key:consumer_secret'")
    key, secret = stored.split(":", 1)
    return key, secret


class WooCommerceService(EcommerceService):
    """
    WooCommerce REST API integration.
    Uses consumer key/secret authentication.
    """

    API_VERSION = "wc/v3"

    # ========== NEW: Price verification tolerance ==========
    # Allow small rounding differences (e.g., $19.999 -> $20.00)
    PRICE_VERIFICATION_TOLERANCE = Decimal("0.02")
    # ========== END NEW ==========

    # The topics the store's webhooks are registered for, and the last word of their names. A
    # product put in the trash is "deleted"; one taken out of it is "restored" and nothing else.
    WEBHOOK_TOPICS = {
        "product.created": "Created",
        "product.updated": "Updated",
        "product.deleted": "Deleted",
        "product.restored": "Restored",
    }
    WEBHOOKS_PER_PAGE = 100  # the most WooCommerce's list gives at once
    WEBHOOK_PAGES = 10

    PRODUCTS_PER_PAGE = 100  # the same limit, for the products asked for by id

    def __init__(self, retry_config: RetryConfig | None = None):
        config = retry_config or RetryConfig(
            max_retries=3,
            base_delay=1.5,
            max_delay=45.0,
        )
        super().__init__(config)

    @property
    def platform_name(self) -> str:
        return "woocommerce"

    # ========== Auth ==========

    def generate_oauth_url(self, store_url: str, state: str, redirect_uri: str) -> str:
        base_url = self.normalize_store_url(store_url)
        return f"{base_url}/wp-admin/admin.php?page=wc-settings&tab=advanced&section=keys"

    async def exchange_oauth_code(self, store_url: str, code: str, redirect_uri: str) -> OAuthResult:
        return OAuthResult(success=False, error="WooCommerce uses API keys, not OAuth")

    async def refresh_access_token(self, store_url: str, refresh_token: str) -> OAuthResult:
        return OAuthResult(success=False, error="WooCommerce keys don't expire")

    async def verify_credentials(self, store_url: str, access_token: str) -> bool:
        try:
            base_url = self.normalize_store_url(store_url)
            key, secret = self._parse_credentials(access_token)
            async with RetryableClient(store_url, "woocommerce", self.retry_config, 15.0) as client:
                await client.get(
                    f"{base_url}/wp-json/{self.API_VERSION}/products",
                    auth=(key, secret),
                    params={"per_page": 1},
                )
                return True
        except Exception:
            return False

    async def may_write(self, store_url: str, access_token: str) -> bool:
        """
        False when the store answers that these keys may not write. WooCommerce refuses every POST of
        a key with the permission "Read" (401) before it looks at what is asked, and a batch of
        nothing, which is asked here, changes nothing. Any other answer, or none, says nothing of the
        keys. For keys that verify_credentials() has found valid: they are what a 401 is about then.
        """
        try:
            url = f"{self.normalize_store_url(store_url)}/wp-json/{self.API_VERSION}/products/batch"
            async with RetryableClient(store_url, "woocommerce", RetryConfig(max_retries=1), 10.0) as client:
                await client.post(url, auth=self._parse_credentials(access_token), json={})
        except httpx.HTTPStatusError as refused:
            return refused.response.status_code != 401
        except Exception:
            return True
        return True

    # ========== Products ==========

    async def fetch_currency(self, store_url: str, access_token: str) -> str | None:
        """
        The code of the currency the store sells in. The route needs keys whose user can manage the
        shop, as the webhooks do. Raises what RetryableClient raises, and ValueError.
        """
        url = f"{self.normalize_store_url(store_url)}/wp-json/{self.API_VERSION}/data/currencies/current"
        async with RetryableClient(store_url, "woocommerce", RetryConfig(max_retries=1), 10.0) as client:
            answer = (await client.get(url, auth=self._parse_credentials(access_token))).json()
        return answer.get("code") if isinstance(answer, dict) else None

    async def fetch_products(
        self,
        store_url: str,
        access_token: str,
        cursor: str | None = None,
        limit: int = 100,
        include_all_statuses: bool = True,  # FIX Bug #4: Include draft/private products by default
        product_ids: Sequence[str] | None = None,
    ) -> ProductSyncResult:
        """
        Fetch products from WooCommerce.

        Args:
            store_url: WooCommerce store URL
            access_token: API credentials (consumer_key:consumer_secret)
            cursor: Pagination cursor (page number as string)
            limit: Max products per page (capped at 100)
            include_all_statuses: If True (default), fetches ALL products regardless of status
                                  (publish, draft, private, pending). If False, only published.
            product_ids: Only those of these products that the list has (see fetch_products_by_id)

        Returns:
            ProductSyncResult with fetched products

        Note (2026-01-28): Changed default behavior to include all statuses. Previously
        only 'publish' status was fetched, causing draft/private products to be missing
        from sync. See Bug #4 in SSP_AUDIT_REPORT.md.
        """
        try:
            key, secret = self._parse_credentials(access_token)
        except ValueError:
            return ProductSyncResult(success=False, error=ERROR_CREDENTIALS_UNREADABLE)
        try:
            page = int(cursor) if cursor else 1
        except ValueError:
            logger.warning("WooCommerce fetch_products: the page cursor is not a page number")
            return ProductSyncResult(success=False, error=ERROR_BAD_PAGE_CURSOR)

        try:
            base_url = self.normalize_store_url(store_url)

            # Build params - only filter by status if explicitly requested
            params = {
                "per_page": min(limit, 100),
                "page": page,
            }

            # FIX Bug #4: By default, don't filter by status so we get ALL products
            # This ensures draft, private, and pending products are also synced
            # WooCommerce API returns all statuses when 'status' param is omitted
            if not include_all_statuses:
                params["status"] = "publish"
            if product_ids is not None:
                params["include"] = ",".join(product_ids)

            async with RetryableClient(store_url, "woocommerce", self.retry_config, 30.0) as client:
                response = await client.get(
                    f"{base_url}/wp-json/{self.API_VERSION}/products",
                    auth=(key, secret),
                    params=params,
                )
                products = [self._parse_product(p) for p in response.json()]
                total_pages = response.headers.get("X-WP-TotalPages")
                if total_pages is not None:
                    has_more = page < int(total_pages)
                else:
                    # FIXED (2026-12-10): a missing page count read as "1 page", so a sync
                    # stopped after the first page, and the full sync then unlinked every
                    # product it had not seen. Some hosts and proxies strip the X-WP-*
                    # headers: without the count, a full page means there may be more, so
                    # keep paging until a page comes back short.
                    has_more = params["per_page"] > 0 and len(products) >= params["per_page"]
                    logger.warning(
                        "WooCommerce answered without X-WP-TotalPages (page %d, %d products): "
                        "paging on until a short page",
                        page,
                        len(products),
                    )

                total = response.headers.get("X-WP-Total") or ""
                return ProductSyncResult(
                    success=True,
                    products=products,
                    has_more=has_more,
                    next_cursor=str(page + 1) if has_more else None,
                    total=int(total) if total.isdecimal() else None,
                )
        except CircuitOpenError:
            return ProductSyncResult(success=False, error="Service temporarily unavailable")
        except StoreUrlNotAllowedError:
            return ProductSyncResult(success=False, error=ERROR_URL_NOT_ALLOWED)
        except httpx.HTTPStatusError as e:
            error_map = {401: "Unauthorized", 429: "Rate limited"}
            return ProductSyncResult(success=False, error=error_map.get(e.response.status_code, ERROR_STORE_ERROR))
        except httpx.RequestError:
            return ProductSyncResult(success=False, error=ERROR_UNREACHABLE)
        except _UNEXPECTED_ANSWER:
            return ProductSyncResult(success=False, error=ERROR_UNEXPECTED_ANSWER)

    async def fetch_products_by_id(
        self, store_url: str, access_token: str, product_ids: Sequence[str]
    ) -> ProductSyncResult:
        """
        Those of `product_ids`, however many, that the store's product list has (BUG-666). A product can
        move from one page of that list to another while the pages are read; asked for by its id it
        cannot be missed. The request is the list's own, so what the list leaves out (a product in the
        trash) is not found here either.

        A store that says there are more than it gave is asked for the rest by their ids again: its
        page 2 could miss one, too. One that says so and gave none of them has not answered.
        """
        found: list[ExternalProduct] = []
        # An id that is no number is no WooCommerce product's, and a store may refuse the whole request for it
        post_ids = [product_id for product_id in product_ids if product_id.isdecimal()]
        for start in range(0, len(post_ids), self.PRODUCTS_PER_PAGE):
            left = set(post_ids[start : start + self.PRODUCTS_PER_PAGE])
            has_more = True
            while left and has_more:
                answer = await self.fetch_products(store_url, access_token, product_ids=sorted(left))
                if not answer.success:
                    return answer
                given = [product for product in answer.products if product.id in left]
                has_more = answer.has_more
                if has_more and not given:
                    return ProductSyncResult(success=False, error=ERROR_UNEXPECTED_ANSWER)
                found += given
                left -= {product.id for product in given}
        return ProductSyncResult(success=True, products=found)

    async def fetch_costs(
        self, store_url: str, access_token: str, items: Collection[StoreItem]
    ) -> dict[StoreItem, ItemCost] | None:
        """
        WooCommerce's "Cost of goods" of these products (see EcommerceService). A merchant has to switch it
        on; until then the answer lacks the field. A variation, linked by hand, has none here.
        """
        key, secret = self._parse_credentials(access_token)
        products_url = f"{self.normalize_store_url(store_url)}/wp-json/{self.API_VERSION}/products"
        item_of = {item[0]: item for item in items if not item[1] and item[0].isdecimal()}
        ids = list(item_of)
        costs: dict[StoreItem, ItemCost] = {}
        async with RetryableClient(store_url, "woocommerce", self.retry_config, 30.0) as client:
            for start in range(0, len(ids), self.PRODUCTS_PER_PAGE):
                params = {
                    "include": ",".join(ids[start : start + self.PRODUCTS_PER_PAGE]),
                    "per_page": self.PRODUCTS_PER_PAGE,
                    "_fields": "id,cost_of_goods_sold",
                }
                answer = (await client.get(products_url, auth=(key, secret), params=params)).json()
                products = [entry for entry in answer if isinstance(entry, dict)] if isinstance(answer, list) else []
                for product in products:
                    item, noted = item_of.get(str(product.get("id"))), product.get("cost_of_goods_sold")
                    cost = ItemCost.noted(noted.get("total_value")) if isinstance(noted, dict) else None
                    if item and cost:
                        costs[item] = cost
                if products and not any("cost_of_goods_sold" in product for product in products):
                    return None
        return costs

    async def fetch_single_product(
        self, store_url: str, access_token: str, external_product_id: str, *, raise_on_failure: bool = False
    ) -> ExternalProduct | None:
        """Fetch one product by ID (raise_on_failure: see EcommerceService)."""
        try:
            base_url = self.normalize_store_url(store_url)
            key, secret = self._parse_credentials(access_token)
            async with RetryableClient(store_url, "woocommerce", self.retry_config, 15.0) as client:
                response = await client.get(
                    f"{base_url}/wp-json/{self.API_VERSION}/products/{external_product_id}",
                    auth=(key, secret),
                )
                data = response.json()
                if raise_on_failure and is_in_trash(data):
                    return None
                return self._parse_product(data)
        except (httpx.HTTPStatusError, httpx.RequestError, *_UNEXPECTED_ANSWER) as exc:
            # Includes StoreUrlNotAllowedError (a ValueError) and credentials in the wrong format.
            gone = isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404
            if raise_on_failure and not gone:
                raise ProductFetchError(exc) from exc
            return None

    def product_in_webhook(self, payload: dict) -> ExternalProduct | None:
        """
        The product that a product.created or product.updated delivery carries: WooCommerce puts in
        it what GET /products/<id> answers at that moment. None for a delivery without it (the id
        alone) or one that cannot be read.
        """
        if not payload.get("name"):
            return None
        try:
            return self._parse_product(payload)
        except _UNEXPECTED_ANSWER:
            return None

    # ========== Orders ==========

    async def fetch_product_sales_data(
        self,
        store_url: str,
        access_token: str,
        external_product_id: str,
        created_at_min: str,
        created_at_max: str,
    ) -> dict | None:
        """
        A product's {revenue, units, currency} in the orders created from created_at_min to created_at_max,
        None, or SalesDataUnavailableError: ShopifyService's method for a WooCommerce store
        (woocommerce_orders.py says which orders count).
        """
        # Imported here: tests/test_woocommerce_service.py imports this module on stand-ins of
        # http_client, retry and circuit_breaker.
        from .shopify_orders import SalesDataUnavailableError
        from .woocommerce_orders import fetch_product_sales

        try:
            keys = self._parse_credentials(access_token)
        except ValueError:
            keys = None
        if keys is None:
            raise SalesDataUnavailableError(SalesDataUnavailableError.TOKEN_UNUSABLE)
        return await fetch_product_sales(
            store_url=store_url,
            orders_url=f"{self.normalize_store_url(store_url)}/wp-json/{self.API_VERSION}/orders",
            keys=keys,
            external_product_id=external_product_id,
            created_at_min=created_at_min,
            created_at_max=created_at_max,
        )

    async def update_price(self, store_url: str, access_token: str, request: PriceUpdateRequest) -> PriceUpdateResponse:
        try:
            base_url = self.normalize_store_url(store_url)
            key, secret = self._parse_credentials(access_token)

            item = self._priced_item(request.external_product_id, request.external_variant_id)

            url = f"{base_url}/wp-json/{self.API_VERSION}/products/{item}"

            async with RetryableClient(store_url, "woocommerce", self.retry_config, 15.0) as client:
                # Which field holds the price depends on the item as it is now. Nothing is written when it
                # cannot be read: a regular price alone would spoil the one of an item on sale.
                now = (await client.get(url, auth=(key, secret))).json()
                if "price" not in now:
                    raise ValueError("not a product: every product and variation has a price, be it an empty one")
                old_price, _ = self._prices_now(now)
                answer = await client.put(url, auth=(key, secret), json=self._fields_to_charge(request, now))

                # ========== NEW: Verify price was actually set ==========
                verification_result = await self._verify_price_update(
                    store_url=store_url,
                    access_token=access_token,
                    external_product_id=request.external_product_id,
                    external_variant_id=request.external_variant_id,
                    expected_price=request.new_price,
                )
                if verification_result["error"] == _CHECK_FAILED_TEXT and self._took_the_price(
                    answer, request.new_price
                ):
                    verification_result = {"success": True}

                if not verification_result["success"]:
                    logger.error(
                        f"Price verification failed for product {request.external_product_id}: "
                        f"expected ${request.new_price}, got ${verification_result.get('actual_price')}. "
                        f"Reason: {verification_result.get('error')}"
                    )
                    return PriceUpdateResponse(
                        result=PriceUpdateResult.FAILED,
                        external_product_id=request.external_product_id,
                        old_price=old_price,
                        new_price=request.new_price,
                        error=f"Price verification failed: {verification_result.get('error')}",
                    )

                logger.info(
                    f"Price update confirmed for product {request.external_product_id}: "
                    f"${old_price} -> ${request.new_price}"
                )
                # ========== END NEW ==========

                return PriceUpdateResponse(
                    result=PriceUpdateResult.SUCCESS,
                    external_product_id=request.external_product_id,
                    old_price=old_price,
                    new_price=request.new_price,
                )
        except CircuitOpenError:
            return PriceUpdateResponse(
                result=PriceUpdateResult.FAILED,
                external_product_id=request.external_product_id,
                error="Service temporarily unavailable",
            )
        except StoreUrlNotAllowedError:
            return PriceUpdateResponse(
                result=PriceUpdateResult.FAILED,
                external_product_id=request.external_product_id,
                error=ERROR_URL_NOT_ALLOWED,
            )
        except httpx.HTTPStatusError as e:
            result_map = {
                401: PriceUpdateResult.UNAUTHORIZED,
                404: PriceUpdateResult.PRODUCT_NOT_FOUND,
                429: PriceUpdateResult.RATE_LIMITED,
            }
            error_map = {401: "Unauthorized", 404: "Product not found", 429: "Rate limited"}
            return PriceUpdateResponse(
                result=result_map.get(e.response.status_code, PriceUpdateResult.FAILED),
                external_product_id=request.external_product_id,
                error=error_map.get(e.response.status_code, ERROR_STORE_ERROR),
            )
        except httpx.RequestError:
            return PriceUpdateResponse(
                result=PriceUpdateResult.FAILED,
                external_product_id=request.external_product_id,
                error=ERROR_UNREACHABLE,
            )
        except _UNEXPECTED_ANSWER:
            return PriceUpdateResponse(
                result=PriceUpdateResult.FAILED,
                external_product_id=request.external_product_id,
                error=ERROR_UNEXPECTED_ANSWER,
            )

    @staticmethod
    def _priced_item(product_id: str, variation_id: str | None) -> str:
        """What holds the price, as in the address after /products/: a variation has one of its own."""
        return f"{product_id}/variations/{variation_id}" if variation_id else str(product_id)

    def _fields_to_charge(self, request: PriceUpdateRequest, now: dict) -> dict[str, str]:
        """
        The fields that make the new price the one the shop charges, for a product or variation that is `now`.

        With a price to cross out, the one asked for or the regular price of an item on sale, the new price
        is the sale price. At or above it nothing is left to cross out, and the sale ends: WooCommerce
        drops a sale price that is not below the regular one, and would charge the regular one.
        """
        _, on_sale_from = self._prices_now(now)
        crossed_out = request.compare_at_price or on_sale_from
        if not crossed_out:
            return {"regular_price": str(request.new_price)}
        if request.new_price >= crossed_out:
            return {"regular_price": str(request.new_price), "sale_price": ""}
        if not request.compare_at_price:
            return {"sale_price": str(request.new_price)}
        fields = {"sale_price": str(request.new_price), "regular_price": str(request.compare_at_price)}
        if on_sale_from is None and (now.get("date_on_sale_from") or now.get("date_on_sale_to")):
            # The dates of a sale that is planned or over would hold this one back. "" clears a date, null keeps it.
            fields |= {"date_on_sale_from": "", "date_on_sale_to": ""}
        return fields

    def _took_the_price(self, answer: httpx.Response, expected_price: Decimal) -> bool:
        """Whether the store's answer to the update, the product or variation as it is now, has the expected price."""
        try:
            price = self._parse_product(answer.json()).price
            return abs(Decimal(str(price)) - Decimal(str(expected_price))) <= self.PRICE_VERIFICATION_TOLERANCE
        except (*_UNEXPECTED_ANSWER, InvalidOperation):
            return False

    # ========== NEW: Price verification method ==========
    async def _verify_price_update(
        self,
        store_url: str,
        access_token: str,
        external_product_id: str,
        external_variant_id: str | None,
        expected_price: Decimal,
    ) -> dict:
        """
        Verify that a price update was actually applied in WooCommerce.

        This catches cases where:
        - WooCommerce silently rejects the update
        - A plugin modifies the price after our update
        - The price is changed by another process

        Args:
            store_url: WooCommerce store URL
            access_token: API credentials
            external_product_id: Product ID in WooCommerce
            external_variant_id: Variant ID if applicable
            expected_price: The price we tried to set

        Returns:
            dict with 'success' (bool), 'actual_price' (Decimal), 'error' (str if failed)
        """
        try:
            # Fetch the product/variant to get current price
            updated_product = await self.fetch_single_product(
                store_url,
                access_token,
                self._priced_item(external_product_id, external_variant_id),
                raise_on_failure=True,
            )

            if not updated_product:
                return {"success": False, "actual_price": None, "error": "Could not fetch product after update"}

            actual_price = updated_product.price
            if actual_price is None:
                return {"success": False, "actual_price": None, "error": "Product has no price after update"}

            # Convert to Decimal for comparison
            actual_price = Decimal(str(actual_price))
            expected_price = Decimal(str(expected_price))

            # Check if prices match (within tolerance for rounding)
            price_diff = abs(actual_price - expected_price)

            if price_diff <= self.PRICE_VERIFICATION_TOLERANCE:
                return {"success": True, "actual_price": actual_price, "error": None}
            else:
                return {
                    "success": False,
                    "actual_price": actual_price,
                    "error": f"Expected {expected_price:.2f}, but WooCommerce shows {actual_price:.2f}",
                }

        except SoftTimeLimitExceeded:
            # An Exception, but Celery's soft time limit ends the task: not a failed read-back (BUG-633).
            raise
        except Exception as e:
            # The type only, no traceback (R10-F): a traceback ends with the exception's text,
            # and Sentry sends its frames' locals, access_token (the store's keys) among them.
            logger.warning(
                "Could not verify the price update for product %s: the check failed (%s)",
                external_product_id,
                e if isinstance(e, ProductFetchError) else type(e).__name__,
            )
            # Not the exception text: it can quote the store's answer.
            return {"success": False, "actual_price": None, "error": _CHECK_FAILED_TEXT}

    # ========== END NEW ==========

    # ========== Webhooks ==========

    async def register_webhooks(
        self, store_url: str, access_token: str, callback_url: str, secret: str
    ) -> list[WebhookRegistration]:
        """
        Have the store send its product changes to `callback_url`, signed with `secret`: one
        webhook per topic.

        `secret` has no default: for a webhook made without one WooCommerce picks a random
        secret that no answer of its API shows, and nothing here can verify its deliveries
        (BUG-640).

        The webhooks the store already sends to `callback_url` are used again. Each gets the
        secret and is set active, for WooCommerce disables a webhook whose deliveries keep
        failing; duplicates are deleted. One that the merchant paused in the store ("paused";
        WooCommerce itself only ever sets "disabled") stays paused: this runs every day. When the
        store's list cannot be read nothing is created: each try would add them all again.

        One result per topic. A webhook that is there but could not be updated is a failure that
        carries its id, for the caller to delete it when the store is disconnected. So it is when the
        circuit breaker opens between two topics: raised, it took the ids of the first ones along.
        """
        auth = self._parse_credentials(access_token)
        webhooks_url = self._webhooks_url(store_url)
        results: list[WebhookRegistration] = []

        async with RetryableClient(store_url, "woocommerce", self.retry_config, 15.0) as client:
            try:
                known = await self._webhooks_sent_to(client, webhooks_url, auth, callback_url)
            except _WEBHOOK_FAILURES as failure:
                error = _webhook_error_text(failure)
                return [WebhookRegistration(success=False, topic=topic, error=error) for topic in self.WEBHOOK_TOPICS]

            for topic, name in self.WEBHOOK_TOPICS.items():
                (webhook_id, paused), *duplicates = known.get(topic) or [(None, False)]
                try:
                    if webhook_id is None:
                        response = await client.post(
                            webhooks_url,
                            auth=auth,
                            json={
                                "name": f"ActualPrice - {name}",
                                "topic": topic,
                                "delivery_url": callback_url,
                                "secret": secret,
                                "status": "active",
                            },
                        )
                        webhook_id = int(response.json()["id"])
                    else:
                        changes = {"secret": secret} if paused else {"secret": secret, "status": "active"}
                        await client.put(f"{webhooks_url}/{webhook_id}", auth=auth, json=changes)
                except (*_WEBHOOK_FAILURES, CircuitOpenError) as failure:
                    results.append(
                        WebhookRegistration(
                            success=False,
                            webhook_id=None if webhook_id is None else str(webhook_id),
                            topic=topic,
                            error=_webhook_error_text(failure),
                        )
                    )
                    continue
                results.append(WebhookRegistration(success=True, webhook_id=str(webhook_id), topic=topic))
                extra = [duplicate for duplicate, _paused in duplicates]
                try:
                    all_deleted = await self._delete_webhooks(client, webhooks_url, auth, extra)
                except CircuitOpenError:
                    all_deleted = False
                if not all_deleted:
                    logger.warning("WooCommerce kept a duplicate webhook for %s: it could not be deleted", topic)
        return results

    async def unregister_webhooks(self, store_url: str, access_token: str, webhook_ids: list[str]) -> bool:
        auth = self._parse_credentials(access_token)
        async with RetryableClient(store_url, "woocommerce", self.retry_config, 15.0) as client:
            return await self._delete_webhooks(client, self._webhooks_url(store_url), auth, webhook_ids)

    def _webhooks_url(self, store_url: str) -> str:
        return f"{self.normalize_store_url(store_url)}/wp-json/{self.API_VERSION}/webhooks"

    async def _webhooks_sent_to(
        self, client: RetryableClient, webhooks_url: str, auth: tuple[str, str], callback_url: str
    ) -> dict[str, list[tuple[int, bool]]]:
        """
        The store's webhooks that are sent to `callback_url`: topic -> (id, whether the merchant
        paused it). The first of several is the one to keep: the oldest that is not paused, so
        that every registration keeps the same one.

        Looks through WEBHOOK_PAGES pages at most (the list has the newest first).
        """
        found: dict[str, list[tuple[int, bool]]] = {}
        for page in range(1, self.WEBHOOK_PAGES + 1):
            response = await client.get(
                webhooks_url, auth=auth, params={"per_page": self.WEBHOOKS_PER_PAGE, "page": page}
            )
            webhooks = response.json()
            for webhook in webhooks:
                if webhook.get("delivery_url") == callback_url:
                    paused = webhook.get("status") == "paused"
                    found.setdefault(webhook["topic"], []).append((int(webhook["id"]), paused))
            total_pages = response.headers.get("X-WP-TotalPages")
            if total_pages is not None:
                more = page < int(total_pages)
            else:  # some hosts strip it (see fetch_products): a full page means there may be more
                more = len(webhooks) >= self.WEBHOOKS_PER_PAGE
            if not more:
                break
        return {topic: sorted(several, key=lambda one: (one[1], one[0])) for topic, several in found.items()}

    async def _delete_webhooks(
        self, client: RetryableClient, webhooks_url: str, auth: tuple[str, str], webhook_ids: list[int] | list[str]
    ) -> bool:
        """Delete the webhooks one by one; True when the store confirmed every one."""
        success = True
        for webhook_id in webhook_ids:
            try:
                await client.delete(f"{webhooks_url}/{webhook_id}", auth=auth, params={"force": "true"})
            except (httpx.HTTPStatusError, httpx.RequestError, StoreUrlNotAllowedError):
                success = False
        return success

    def verify_webhook_signature(self, payload: bytes, signature: str, secret: str) -> bool:
        # Compared as bytes: hmac.compare_digest() raises TypeError for a str with non-ASCII
        # characters, so such an X-WC-Webhook-Signature header was a 500 instead of a 401.
        if not isinstance(signature, str) or not isinstance(secret, str):
            return False
        expected = base64.b64encode(hmac.new(secret.encode(), payload, hashlib.sha256).digest())
        return hmac.compare_digest(expected, signature.encode("utf-8", "surrogatepass"))

    # ========== Health ==========

    async def health_check(self, store_url: str, access_token: str) -> ConnectionStatus:
        try:
            base_url = self.normalize_store_url(store_url)
            key, secret = self._parse_credentials(access_token)
            async with RetryableClient(store_url, "woocommerce", RetryConfig(max_retries=1), 10.0) as client:
                await client.get(
                    f"{base_url}/wp-json/{self.API_VERSION}/products",
                    auth=(key, secret),
                    params={"per_page": 1},
                )
                return ConnectionStatus.HEALTHY
        except httpx.HTTPStatusError as e:
            status_map = {401: ConnectionStatus.UNAUTHORIZED, 429: ConnectionStatus.RATE_LIMITED}
            return status_map.get(e.response.status_code, ConnectionStatus.UNHEALTHY)
        except (httpx.RequestError, ValueError):
            # ValueError: the store URL is not allowed (StoreUrlNotAllowedError), or the
            # stored credentials are not "key:secret". Either way the health poll, which
            # loops over every integration, gets an answer instead of an exception.
            return ConnectionStatus.UNHEALTHY

    # ========== Helpers ==========

    def _parse_credentials(self, access_token: str) -> tuple[str, str]:
        return parse_credentials(access_token)

    @staticmethod
    def _prices_now(item: dict) -> tuple[float | None, float | None]:
        """
        What the shop charges for a product or variation, and the regular price it crosses out beside it:
        None when the item is not on sale now.

        `price` is what the shop charges, and `on_sale` goes by the sale's dates. A `sale_price` says nothing
        about today: it is there before a planned sale begins and, since WooCommerce 10.5, after a sale has
        ended, and a product given away (a sale price of 0) is answered with an empty one.
        """
        price = float(item["price"]) if item.get("price") else None
        regular = float(item["regular_price"]) if item.get("regular_price") else None
        if price is None or regular is None:
            return price, None
        on_sale = item.get("on_sale")
        if not isinstance(on_sale, bool):
            on_sale = bool(item.get("sale_price")) and price < regular
        return price, regular if on_sale else None

    def _parse_product(self, data: dict) -> ExternalProduct:
        # WooCommerce returns variations as IDs (integers) in product list,
        # not full objects. Full variation data requires separate API calls.
        variations_data = data.get("variations", [])
        variants = []
        for v in variations_data:
            if isinstance(v, dict):
                # Full variation object (from single product or variation endpoint)
                price, compare_at = self._prices_now(v)
                variants.append(
                    ExternalProductVariant(
                        id=str(v.get("id")),
                        title=v.get("attributes", [{}])[0].get("option", "") if v.get("attributes") else "",
                        price=price,
                        sku=v.get("sku"),
                        inventory_quantity=v.get("stock_quantity"),
                        compare_at_price=compare_at,
                    )
                )
            elif isinstance(v, int):
                # Just a variation ID - skip for now (no full data available)
                # Variable products will need separate API calls to fetch variation details
                pass

        images = [
            img.get("src")
            for img in data.get("images", [])
            if img.get("src") and img.get("src", "").startswith(("https://", "http://"))
        ]

        price, compare_at = self._prices_now(data)

        return ExternalProduct(
            id=str(data.get("id")),
            title=data.get("name", ""),
            price=price,
            compare_at_price=compare_at,
            sku=data.get("sku"),
            description=data.get("description", ""),
            inventory_quantity=data.get("stock_quantity"),
            product_type=data.get("type", "simple"),
            vendor="",
            tags=[t.get("name") for t in data.get("tags", [])],
            images=images,
            variants=variants if variants else None,
            created_at=self._parse_datetime(data.get("date_created")),
            updated_at=self._parse_datetime(data.get("date_modified")),
        )

    def _parse_datetime(self, date_str: str | None) -> datetime | None:
        if not date_str:
            return None
        try:
            return datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        except ValueError:
            return None
