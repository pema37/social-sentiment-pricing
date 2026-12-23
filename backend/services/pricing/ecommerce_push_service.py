# backend/services/pricing/ecommerce_push_service.py
"""
E-commerce Push Service - Handles pushing prices to connected platforms.

Supports multi-platform: pushes to ALL active integrations for a product.

PATCHED (2026-02-21):
- Added missing db.commit() after updating link metadata on successful push
- Fixed Decimal → float type mismatch on external_price assignment
- Moved imports to module level
- Reuse cached service instances instead of re-instantiating per push

FIXED (2026-03-29): AP-003 — Two push bugs resolved:

BUG 4 — overall_success = len(successful) > 0 meant a partial failure
  (Shopify fails, WooCommerce succeeds) was reported as overall success,
  causing recommendation.status = APPLIED even though one platform never
  received the update. Fixed: overall_success = len(failed) == 0.
  Policy: ALL platforms must succeed. Any failure = push failure.

BUG 5 — UNAUTHORIZED from shopify_pricing.py was mapped to generic
  "API_ERROR" error_code, indistinguishable from a network error.
  Fixed: UNAUTHORIZED result gets its own branch in _push_to_platform()
  with reconnect-CTA language in the error string, and the aggregate
  result surfaces error_code = "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
  when any platform fails with a scope/auth error.

FIXED (2026-12-11): BUG-323 — push_price() decided "reconnect required" from the
  word "reconnect" in a platform's error text: a token the store rejected with
  HTTP 401 (text "HTTP 401") was reported as a plain push failure, and any other
  failure whose text held the word asked the merchant to reconnect. The per-link
  result of an UNAUTHORIZED answer now carries error_code INVALID_CREDENTIALS
  (as price_push_service gives it), and push_price() decides from that code.
FIXED (2026-12-11): pricing-r2-5 — the text of an unexpected exception (a
  database error carries SQL and its parameters) is logged, no longer returned:
  the result's error reaches the merchant through the API and the failure note.
FIXED (2026-12-11): pricing-r3-1 — the result's platform named the platform once per
  variant link ("shopify, shopify, ..."): 6 Shopify variants overflowed
  price_recommendations.applied_to_platform (VARCHAR(50)) and the apply's final commit
  failed after every store had taken the price. Each platform is named once now.
FIXED (2026-12-11): pricing-r3-2 / audit-r2-1 — every push sent the product's one price
  to all its variant links, overwriting the variants that had another price. When the
  links to push disagree on the store price, nothing is pushed: VARIANT_PRICES_DIFFER.
FIXED (2026-12-11): pricing-r3-10 — a stored token that cannot be decrypted (Bug 313.01)
  is a credentials failure (INVALID_CREDENTIALS, so CREDENTIALS_INVALID_RECONNECT_REQUIRED):
  reconnecting the store stores a token under the current key. It was ALL_PLATFORMS_FAILED.
FIXED (2026-12-11): push_price() pushes the links oldest first (created_at, then id). Its
  query had no ORDER BY, so the order of the pushes and of the platform names in the result
  ("shopify, woocommerce" or "woocommerce, shopify") followed the database's row order.
"""

import logging
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.encryption import decrypt_token
from models.integration import (
    EcommercePlatform,
    Integration,
    IntegrationStatus,
    ProductIntegrationLink,
)
from models.product import Product
from services.integration.base import (
    EcommerceService,
    PriceUpdateRequest,
    PriceUpdateResult,
)
from services.integration.shopify_service import ShopifyService
from services.integration.token_manager import TokenRefreshUnavailableError, get_access_token
from services.integration.woocommerce_service import WooCommerceService

logger = logging.getLogger(__name__)

# The per-link error_code of a store that refused the credentials (an UNAUTHORIZED answer:
# a token rejected, or a missing write scope). Same code as price_push_service.
INVALID_CREDENTIALS = "INVALID_CREDENTIALS"

# What a result says in place of an unexpected exception's own text, which is logged.
_UNEXPECTED_ERROR = "Unexpected error while pushing the price to the store"

# pricing-r3-2 / audit-r2-1: the answer when a product's store links (its variants, or its
# stores) disagree on the price. ActualPrice keeps one price per product; pushing it to every
# link would overwrite the variants that have another.
VARIANT_PRICES_DIFFER = "VARIANT_PRICES_DIFFER"
VARIANT_PRICES_DIFFER_MESSAGE = (
    "This product's variants have different prices in your store, so ActualPrice can't apply one price "
    "to all of them. Change these prices in your store."
)
# Store prices at most this far apart count as one price.
_SAME_PRICE_TOLERANCE = Decimal("0.01")


def _store_price(value) -> Decimal | None:
    """A link's store price as an exact decimal (a float as it prints: 10.01, not
    10.0099999...); None when it is unknown or not a number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        price = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return price if price.is_finite() else None


def variant_prices_differ(store_prices: Iterable) -> bool:
    """
    Whether one price cannot be pushed to all of a product's store links: there is more than one
    link, and their store prices (ProductIntegrationLink.external_price) are more than 0.01 apart,
    or one of them is unknown. One link never differs.
    """
    prices = [_store_price(price) for price in store_prices]
    if len(prices) <= 1:
        return False
    if any(price is None for price in prices):
        return True
    return max(prices) - min(prices) > _SAME_PRICE_TOLERANCE


class EcommercePushService:
    """Handles pushing price updates to e-commerce platforms."""

    def __init__(self, db: AsyncSession):
        self.db = db
        # Per-instance service cache — prevents shared circuit breaker across merchants
        self._services: dict[EcommercePlatform, EcommerceService] = {}

    def _get_service(self, platform: EcommercePlatform) -> EcommerceService:
        """Get the appropriate e-commerce service (cached per instance)."""
        if platform not in self._services:
            if platform == EcommercePlatform.SHOPIFY:
                self._services[platform] = ShopifyService()
            elif platform == EcommercePlatform.WOOCOMMERCE:
                self._services[platform] = WooCommerceService()
            else:
                raise ValueError(f"Unsupported platform: {platform}")
        return self._services[platform]

    async def push_price(self, product: Product, *, compare_at_price: float | None = None) -> dict:
        """
        Push price update to ALL connected e-commerce platforms.

        AP-003: overall_success requires ALL platforms to succeed.
        A partial success (one platform ok, one fails) is reported as
        failure so recommendation.status never reaches APPLIED unless
        every linked platform confirmed the price change.

        pricing-r3-2: when the product has more than one link to push and their store
        prices differ by more than 0.01, or one is unknown, no store is called and the
        result is VARIANT_PRICES_DIFFER.

        Args:
            compare_at_price: optional compare-at price sent with the price to every link.

        Returns:
            dict with success status, platforms pushed (each platform named once), and details
        """
        try:
            # Get ALL active product integration links, oldest first (created_at, then id: the
            # order PriceSyncService chooses a product's link by), so the pushes, and the platform
            # names of the result, come in the same order whatever order the rows are stored in.
            stmt = (
                select(ProductIntegrationLink)
                .join(Integration, ProductIntegrationLink.integration_id == Integration.id)
                .where(ProductIntegrationLink.product_id == product.id)
                .where(ProductIntegrationLink.sync_enabled)
                .where(Integration.status == IntegrationStatus.ACTIVE)
                .order_by(ProductIntegrationLink.created_at.asc(), ProductIntegrationLink.id.asc())
            )
            result = await self.db.execute(stmt)
            links = list(result.scalars().all())

            if not links:
                logger.warning(f"Product {product.id} not linked to any ACTIVE platform")
                return {
                    "platform": None,
                    "success": False,
                    "error": "Product not linked to any active platform",
                    "error_code": "NO_ACTIVE_INTEGRATION_LINK",
                }

            # pricing-r3-2 / audit-r2-1: the product's one price would overwrite the variants
            # (or stores) that have another. Decided before any store is called.
            if variant_prices_differ(link.external_price for link in links):
                logger.warning(
                    f"Product {product.id}: its {len(links)} store links do not share one price; nothing pushed"
                )
                return {
                    "platform": None,
                    "success": False,
                    "error": VARIANT_PRICES_DIFFER_MESSAGE,
                    "error_code": VARIANT_PRICES_DIFFER,
                    "platforms_pushed": 0,
                    "platforms_failed": 0,
                }

            # Push to EACH active platform/variant link. The compare-at price is passed only
            # when there is one: an applied recommendation's call stays (product, link).
            extra = {} if compare_at_price is None else {"compare_at_price": compare_at_price}
            push_results = []
            for link in links:
                single_result = await self._push_to_platform(product, link, **extra)
                push_results.append(single_result)

            # Flush link metadata updates (last_price_push_at, external_price)
            # after all pushes. Using flush() instead of commit() so the caller
            # (auto_approve_and_apply) controls the transaction boundary.
            # This keeps product price change + link metadata + approval status
            # in a single atomic commit.
            try:
                await self.db.flush()
            except Exception:
                logger.exception(f"Failed to flush link metadata for product {product.id}")
                await self.db.rollback()
                return {
                    "platform": None,
                    "success": False,
                    "error": "The store took the new price, but ActualPrice could not record the push. Try again.",
                    "error_code": "METADATA_FLUSH_FAILED",
                    "details": push_results,
                }

            # Aggregate results
            successful = [r for r in push_results if r["success"]]
            failed = [r for r in push_results if not r["success"]]

            # AP-003 BUG 4 FIX: ALL platforms must succeed.
            # Previously len(successful) > 0 let partial failures through,
            # causing APPLIED status even when Shopify never got the update.
            overall_success = len(failed) == 0

            # AP-003 BUG 5: surface UNAUTHORIZED specifically so the frontend
            # shows a reconnect CTA instead of a generic "push failed" message.
            # BUG-323: decided by the per-link code, not by a word in the error text.
            unauthorized_failures = [r for r in failed if r.get("error_code") == INVALID_CREDENTIALS]

            # pricing-r3-1: each platform once, in the order of the pushes ("shopify",
            # "shopify, woocommerce"): one name per variant link overflowed applied_to_platform.
            platforms_pushed = list(dict.fromkeys(r["platform"] for r in successful))
            platforms_failed = [f"{r['platform']}: {r['error']}" for r in failed]

            if overall_success:
                return {
                    "platform": ", ".join(platforms_pushed),
                    "success": True,
                    "platforms_pushed": len(successful),
                    "platforms_failed": 0,
                    "details": push_results,
                }
            else:
                error_code = (
                    "CREDENTIALS_INVALID_RECONNECT_REQUIRED" if unauthorized_failures else "ALL_PLATFORMS_FAILED"
                )
                return {
                    "platform": ", ".join(platforms_pushed) if platforms_pushed else None,
                    "success": False,
                    "error": f"Platform push failed: {'; '.join(platforms_failed)}",
                    "error_code": error_code,
                    "platforms_pushed": len(successful),
                    "platforms_failed": len(failed),
                    "details": push_results,
                }

        except Exception:
            logger.exception(f"Error pushing to e-commerce for product {product.id}")
            return {
                "platform": None,
                "success": False,
                "error": _UNEXPECTED_ERROR,
                "error_code": "EXCEPTION",
            }

    async def _push_to_platform(
        self,
        product: Product,
        link: ProductIntegrationLink,
        *,
        compare_at_price: float | None = None,
    ) -> dict:
        """Push price update to a single e-commerce platform/variant link."""
        try:
            integration = await self.db.get(Integration, link.integration_id)

            if not integration:
                return {
                    "platform": "unknown",
                    "success": False,
                    "error": "Integration not found",
                    "error_code": "INTEGRATION_NOT_FOUND",
                }

            platform_name = integration.platform.value

            if integration.status != IntegrationStatus.ACTIVE:
                return {
                    "platform": platform_name,
                    "success": False,
                    "error": f"Integration status: {integration.status.value}",
                    "error_code": "INTEGRATION_INACTIVE",
                }

            try:
                access_token = await get_access_token(self.db, integration, decrypt=decrypt_token)
            except TokenRefreshUnavailableError:
                # FIXED (2026-12-15): the Shopify token expired and could not be refreshed
                # just now. Transient, so not INVALID_CREDENTIALS: the push fails as
                # ALL_PLATFORMS_FAILED and can be tried again, without a reconnect prompt.
                logger.warning(f"The Shopify token of integration {integration.id} could not be refreshed yet")
                return {
                    "platform": platform_name,
                    "success": False,
                    "error": "Could not refresh the store's access token just now",
                    "error_code": "TOKEN_REFRESH_UNAVAILABLE",
                }
            except Exception as e:
                # pricing-r3-10 (Bug 313.01): a token stored under another ENCRYPTION_KEY, or no
                # token. Reconnecting the store stores one under the current key, so this is a
                # credentials failure (until 2026-12-11: TOKEN_DECRYPT_FAILED, which made the push
                # ALL_PLATFORMS_FAILED). Only the exception's type is logged, never a token.
                logger.error(
                    f"Could not decrypt the token of integration {integration.id}: {type(e).__name__} "
                    "(reconnect required)"
                )
                return {
                    "platform": platform_name,
                    "success": False,
                    "error": "Failed to decrypt store credentials",
                    "error_code": INVALID_CREDENTIALS,
                }

            # Build price update request (includes variant_id for variant-level targeting)
            request = PriceUpdateRequest(
                external_product_id=link.external_product_id,
                external_variant_id=link.external_variant_id,
                new_price=float(product.current_price),
                compare_at_price=compare_at_price,
            )

            try:
                service = self._get_service(integration.platform)
            except ValueError:
                return {
                    "platform": platform_name,
                    "success": False,
                    "error": "Unsupported platform",
                    "error_code": "UNSUPPORTED_PLATFORM",
                }

            response = await service.update_price(
                store_url=integration.store_url,
                access_token=access_token,
                request=request,
            )

            if response.result == PriceUpdateResult.SUCCESS:
                now = datetime.now(UTC)
                link.last_price_push_at = now
                # Use float — model field is Optional[float], not Decimal
                link.external_price = float(product.current_price)
                if compare_at_price is not None:
                    link.external_compare_at_price = float(compare_at_price)
                link.updated_at = now
                self.db.add(link)
                # Note: flush/commit happens in push_price() after all links processed

                return {
                    "platform": platform_name,
                    "success": True,
                    "link_id": str(link.id),
                    "external_id": link.external_product_id,
                    "external_variant_id": link.external_variant_id,
                    "new_price": float(product.current_price),
                    "old_price": response.old_price,
                }

            elif response.result == PriceUpdateResult.UNAUTHORIZED:
                # AP-003 BUG 5 FIX: scope error (write_products missing) or
                # token revoked. The INVALID_CREDENTIALS code (BUG-323: until
                # 2026-12-11 the word "reconnect" in the text) makes push_price()
                # set error_code = CREDENTIALS_INVALID_RECONNECT_REQUIRED, and
                # the frontend renders the correct action for the merchant.
                logger.warning(
                    f"Price push UNAUTHORIZED for integration {integration.id} "
                    f"({platform_name}): {response.error}. "
                    "Merchant may need to reconnect to grant write_products scope."
                )
                return {
                    "platform": platform_name,
                    "success": False,
                    "error": response.error or "The store refused the stored credentials — reconnect required",
                    "error_code": INVALID_CREDENTIALS,
                }

            else:
                return {
                    "platform": platform_name,
                    "success": False,
                    "external_id": link.external_product_id,
                    "external_variant_id": link.external_variant_id,
                    "error": response.error,
                    "error_code": "API_ERROR",
                }

        except Exception:
            logger.exception(f"Error pushing to platform for link {link.id}")
            return {
                "platform": "unknown",
                "success": False,
                "error": _UNEXPECTED_ERROR,
                "error_code": "EXCEPTION",
            }
