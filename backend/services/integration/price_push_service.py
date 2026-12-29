# backend/services/integration/price_push_service.py

"""
Price Push Service - PUSH operations

Pushes price changes FROM SSP TO e-commerce platforms.

PATCHED: Added error codes for frontend handling (Issue 2 fix)

PATCHED (2026-02-21):
- Added optional external_variant_id param for variant-level targeting
- push_all_pending_prices now handles multiple variant links per product
- Cleaned up unused List import

PATCHED (2026-12-10):
- push_price_to_platform sends a price_update event (services/pricing/price_events.py)
  once a changed product price is committed

PATCHED (2026-12-11):
- push_price_to_platform commits a changed product price with its PriceHistory row
  (reason MANUAL, services/pricing/price_audit.py)
- pricing-r3-2 / audit-r2-1: push_all_pending_prices pushed the product's one price to every
  variant link whose store price differed, overwriting variants that have another price. A
  product whose active links do not share one store price is now pushed to none of them
  (VARIANT_PRICES_DIFFER), as EcommercePushService.push_price does.
- push_all_pending_prices no longer returns an exception's text; a decrypt failure logs only
  the exception's type.
- A store that did not take the price is answered with a fixed text per error_code
  (_PUSH_FAILURE_TEXT): the store client's own text (an exception's, such as a connection
  error's, or the store's answer) reached the merchant through POST /integrations/{id}/push-prices.
  It is logged only.
- The variant check of push_all_pending_prices chooses the store's products by a subquery: one
  bind parameter per product broke a store with more than about 32,766 linked products
  (asyncpg takes at most 32767).
"""

import asyncio
import logging
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.encryption import decrypt_token
from models.integration import (
    Integration,
    IntegrationStatus,
    ProductIntegrationLink,
)
from models.product import Product
from services.integration.exceptions import CredentialsInvalidError
from services.integration.stored_credentials import credential_reader, record_reconnect_required
from services.integration.token_manager import TokenRefreshUnavailableError, get_access_token

from .schemas import PriceUpdateRequest, PriceUpdateResult
from .sync_service import SyncService  # Reuse get_service()

logger = logging.getLogger(__name__)

# What push_price_to_platform answers for a store that did not take the price: a fixed text per
# error_code, never the store client's own (an exception's text, or the store's answer).
_PUSH_FAILURE_TEXT = {
    "UPDATE_FAILED": "The store did not take the new price",
    "INVALID_CREDENTIALS": "The store refused ActualPrice's credentials",
    "PRODUCT_NOT_FOUND_IN_STORE": "The product was not found in the store",
    "RATE_LIMITED": "The store refused the update: too many requests",
}


def utc_now() -> datetime:
    """Return current UTC time as naive datetime."""
    return datetime.now(UTC)


class PricePushService:
    """
    Pushes price changes to e-commerce platforms.

    Methods:
    - push_price_to_platform: Push single product price (optionally variant-specific)
    - push_all_pending_prices: Push all products with price differences
    - check_product_can_push: Frontend preflight check
    """

    PUSH_TIMEOUT_SECONDS = 30

    def __init__(self, db: AsyncSession):
        self.db = db

    async def _get_integration(self, integration_id: UUID, user_id: UUID | None) -> Integration:
        """Fetch and validate integration."""
        query = select(Integration).where(Integration.id == integration_id)
        if user_id:
            query = query.where(Integration.user_id == user_id)

        result = await self.db.execute(query)
        integration = result.scalars().first()

        if not integration:
            raise ValueError("Integration not found")
        if integration.status != IntegrationStatus.ACTIVE:
            raise ValueError("Integration is not active")

        return integration

    async def push_price_to_platform(
        self,
        integration_id: UUID,
        product_id: UUID,
        new_price: float,
        user_id: UUID | None = None,
        external_variant_id: str | None = None,
    ) -> dict:
        """
        Push a price update to the e-commerce platform.

        Args:
            integration_id: Target integration
            product_id: SSP product ID
            new_price: New price to push
            user_id: Optional owner filter
            external_variant_id: Optional. If provided, targets this specific
                variant. If not, picks the first enabled link (backward compat).

        Returns:
            dict with result details including error_code for frontend
        """
        try:
            integration = await self._get_integration(integration_id, user_id)
        except ValueError as e:
            error_msg = str(e)
            if "not found" in error_msg.lower():
                return {
                    "success": False,
                    "product_id": str(product_id),
                    "error": "Store integration not found",
                    "error_code": "INTEGRATION_NOT_FOUND",
                    "suggestion": "Reconnect your store in the Integrations page.",
                }
            elif "not active" in error_msg.lower():
                return {
                    "success": False,
                    "product_id": str(product_id),
                    "error": "Store integration is not active",
                    "error_code": "INTEGRATION_INACTIVE",
                    "suggestion": "Check your store connection status in Integrations.",
                }
            raise

        # FIX: Build link query with optional variant filter
        stmt = select(ProductIntegrationLink).where(
            ProductIntegrationLink.integration_id == integration_id,
            ProductIntegrationLink.product_id == product_id,
            ProductIntegrationLink.sync_enabled,
        )
        if external_variant_id is not None:
            stmt = stmt.where(ProductIntegrationLink.external_variant_id == external_variant_id)

        result = await self.db.execute(stmt)
        link = result.scalars().first()

        if not link:
            # Check if link exists but sync is disabled
            stmt_check = select(ProductIntegrationLink).where(
                ProductIntegrationLink.integration_id == integration_id,
                ProductIntegrationLink.product_id == product_id,
            )
            if external_variant_id is not None:
                stmt_check = stmt_check.where(ProductIntegrationLink.external_variant_id == external_variant_id)
            result_check = await self.db.execute(stmt_check)
            link_disabled = result_check.scalars().first()

            if link_disabled:
                logger.warning(f"Sync disabled for product {product_id}")
                return {
                    "success": False,
                    "product_id": str(product_id),
                    "error": "Price sync is disabled for this product",
                    "error_code": "SYNC_DISABLED",
                    "suggestion": "Enable sync for this product in the Integrations page.",
                }

            logger.error(f"No ProductIntegrationLink for product {product_id}")
            return {
                "success": False,
                "product_id": str(product_id),
                "error": "Product not linked to store. Please sync your products first.",
                "error_code": "MISSING_INTEGRATION_LINK",
                "suggestion": "Go to Integrations → Your Store → Sync Products",
            }

        service = SyncService.get_service(integration.platform)

        await self.db.commit()  # the connection goes back to the pool while the store answers (BUG-726)
        try:
            access_token = await get_access_token(
                self.db, integration, decrypt=credential_reader(integration, decrypt_token)
            )
        except TokenRefreshUnavailableError:
            # FIXED (2026-12-15): the Shopify token expired and could not be refreshed just
            # now. Transient: try again later, no reconnect.
            logger.warning(f"Store token of integration {integration_id} could not be refreshed yet")
            return {
                "success": False,
                "product_id": str(product_id),
                "error": "Could not refresh the store's access token just now",
                "error_code": "TOKEN_REFRESH_UNAVAILABLE",
                "suggestion": "Please try again in a few minutes.",
            }
        except CredentialsInvalidError:
            # Only a reconnect helps, and only a store in ERROR can be reconnected (BUG-012).
            await record_reconnect_required(self.db, integration)
            await self.db.commit()
            logger.warning(f"The store credentials of integration {integration_id} cannot be used: reconnect required")
            return {
                "success": False,
                "product_id": str(product_id),
                "error": "Failed to decrypt store credentials",
                "error_code": CredentialsInvalidError.DEFAULT_MESSAGE,
                "suggestion": "Reconnect your store to refresh credentials.",
            }
        except Exception as e:
            # The exception's type only: never a token, nor text that could hold one.
            logger.error(f"No store token for integration {integration_id}: {type(e).__name__}")
            return {
                "success": False,
                "product_id": str(product_id),
                "error": "Could not use the store's credentials just now",
                "error_code": "CREDENTIAL_ERROR",
                "suggestion": "Please try again in a few minutes.",
            }

        request = PriceUpdateRequest(
            external_product_id=link.external_product_id,
            external_variant_id=link.external_variant_id,
            new_price=new_price,
        )

        try:
            response = await asyncio.wait_for(
                service.update_price(
                    store_url=integration.store_url,
                    access_token=access_token,
                    request=request,
                ),
                timeout=self.PUSH_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.error(f"Price push timed out for product {product_id}")
            return {
                "success": False,
                "product_id": str(product_id),
                "error": "Request timed out - store not responding",
                "error_code": "TIMEOUT",
                "suggestion": "Your store may be slow. Please try again later.",
            }

        if response.result == PriceUpdateResult.SUCCESS:
            # Deferred import: importing this module stays free of services.pricing.
            from services.pricing.ecommerce_push_service import record_links_after_commit, write_push_to_links

            now = utc_now()
            link_id, variant_id = link.id, link.external_variant_id
            store_product_id, platform = link.external_product_id, integration.platform.value

            # Also update the product's current_price (pricing engine owns this)
            stmt = select(Product).where(Product.id == product_id)
            result = await self.db.execute(stmt)
            product = result.scalars().first()
            price_change = None  # (owner, old price) when the product's price is set here
            if product:
                price_change = (product.user_id, product.current_price)
                product.current_price = new_price
                product.updated_at = now
                self.db.add(product)
                # Deferred imports: importing this module stays free of services.pricing.
                from models.price_history import ChangeReason
                from services.pricing.price_audit import record_price_change

                # A price chosen by the merchant, not by a recommendation. Nothing is recorded
                # when it is the product's price already (what push_all_pending_prices pushes).
                record_price_change(
                    self.db,
                    product_id=product.id,
                    user_id=price_change[0],
                    old_price=price_change[1],
                    new_price=new_price,
                    reason=ChangeReason.MANUAL,
                )

            # BUG-930: the store has the price. When the link's push data cannot be written, the
            # product's price and its history row are committed without it.
            push = {
                "unrecorded_links": {
                    "product_id": product_id,
                    "link_ids": [link_id],
                    "values": {"last_price_push_at": now, "external_price": new_price, "updated_at": now},
                }
            }
            await self.db.flush()  # the price first: only the link's write may fail without a word
            recorded = await write_push_to_links(self.db, **push["unrecorded_links"])
            await self.db.commit()
            if not recorded:
                await record_links_after_commit(self.db, push)

            logger.info(f"Price pushed to {platform}: product={product_id}, variant={variant_id}, price={new_price}")

            if price_change is not None:
                # Deferred import: importing this module stays free of services.pricing.
                from services.pricing.price_events import emit_price_changed

                owner_id, old_price = price_change
                await emit_price_changed(product_id, owner_id, old_price, new_price)

            return {
                "success": True,
                "product_id": str(product_id),
                "external_product_id": store_product_id,
                "external_variant_id": variant_id,
                "old_price": float(response.old_price) if response.old_price else None,
                "new_price": new_price,
            }
        else:
            error_code = "UPDATE_FAILED"
            suggestion = "Check your store and try again."

            if response.result == PriceUpdateResult.UNAUTHORIZED:
                error_code = "INVALID_CREDENTIALS"
                suggestion = "Your store credentials have expired. Please reconnect your store."
            elif response.result == PriceUpdateResult.PRODUCT_NOT_FOUND:
                error_code = "PRODUCT_NOT_FOUND_IN_STORE"
                suggestion = "This product may have been deleted from your store. Re-sync products."
            elif response.result == PriceUpdateResult.RATE_LIMITED:
                error_code = "RATE_LIMITED"
                suggestion = "Too many requests to your store. Please wait a few minutes."

            # The store client's text (an exception's, or the store's answer) is logged, not returned.
            logger.error(f"Price push failed for product {product_id}: {response.error} (code: {error_code})")

            return {
                "success": False,
                "product_id": str(product_id),
                "external_product_id": link.external_product_id,
                "external_variant_id": link.external_variant_id,
                "error": _PUSH_FAILURE_TEXT[error_code],
                "error_code": error_code,
                "suggestion": suggestion,
            }

    async def push_all_pending_prices(
        self,
        integration_id: UUID,
        user_id: UUID | None = None,
    ) -> dict:
        """
        Push all products where local price differs from external price.

        FIX: Now iterates over variant-level links, so each variant gets
        pushed individually with the correct external_variant_id.

        pricing-r3-2 (2026-12-11): a product whose active links do not share one store
        price is pushed to none of them: its links that need a push are counted as failed,
        with error_code VARIANT_PRICES_DIFFER.

        Returns:
            dict with summary of results
        """
        integration = await self._get_integration(integration_id, user_id)

        stmt = (
            select(ProductIntegrationLink, Product)
            .join(Product, ProductIntegrationLink.product_id == Product.id)
            .where(ProductIntegrationLink.integration_id == integration_id)
            .where(ProductIntegrationLink.sync_enabled)
        )
        result = await self.db.execute(stmt)
        links_with_products = result.all()

        # Decided before any store is called, from the store prices as they are now.
        variants_differ = await self._products_whose_variant_prices_differ(integration_id)

        pushed = 0
        failed = 0
        skipped = 0
        errors: list[dict] = []
        reconnect: dict | None = None  # the answer for every product, once the credentials cannot be used

        for link, product in links_with_products:
            local_price = float(product.current_price) if product.current_price else 0
            external_price = float(link.external_price) if link.external_price else 0

            # Skip if prices match (within $0.01)
            if abs(local_price - external_price) < 0.01:
                skipped += 1
                continue

            if product.id in variants_differ:
                from services.pricing.ecommerce_push_service import (
                    VARIANT_PRICES_DIFFER,
                    VARIANT_PRICES_DIFFER_MESSAGE,
                )

                failed += 1
                errors.append(
                    {
                        "product_id": str(product.id),
                        "product_name": product.name,
                        "external_variant_id": link.external_variant_id,
                        "error": VARIANT_PRICES_DIFFER_MESSAGE,
                        "error_code": VARIANT_PRICES_DIFFER,
                    }
                )
                continue

            try:
                # FIX: Pass external_variant_id so each variant link is targeted correctly
                push_result = reconnect or await self.push_price_to_platform(
                    integration_id=integration_id,
                    product_id=product.id,
                    new_price=local_price,
                    user_id=user_id,
                    external_variant_id=link.external_variant_id,
                )
                if push_result.get("error_code") == CredentialsInvalidError.DEFAULT_MESSAGE:
                    reconnect = push_result

                if push_result["success"]:
                    pushed += 1
                else:
                    failed += 1
                    errors.append(
                        {
                            "product_id": str(product.id),
                            "product_name": product.name,
                            "external_variant_id": link.external_variant_id,
                            "error": push_result.get("error"),
                            "error_code": push_result.get("error_code"),
                        }
                    )

            except Exception as e:
                # The type only: the text of an exception (SQL and its parameters, a store's
                # answer) is neither logged here nor returned.
                logger.error(f"Failed to push price for product {product.id}: {type(e).__name__}")
                failed += 1
                errors.append(
                    {
                        "product_id": str(product.id),
                        "product_name": product.name,
                        "external_variant_id": link.external_variant_id,
                        "error": "Unexpected error while pushing the price to the store",
                        "error_code": "UNKNOWN_ERROR",
                    }
                )

        logger.info(
            f"Price push completed for {integration.store_url}: pushed={pushed}, failed={failed}, skipped={skipped}"
        )

        return {
            "total": len(links_with_products),
            "pushed": pushed,
            "failed": failed,
            "skipped": skipped,
            "errors": errors[:10],
        }

    async def _products_whose_variant_prices_differ(self, integration_id: UUID) -> set[UUID]:
        """
        pricing-r3-2 / audit-r2-1: the products linked to this integration (by a sync-enabled
        link: those push_all_pending_prices pushes) whose active links (sync enabled, on an active
        integration of any store: the links EcommercePushService.push_price pushes to) do not
        share one store price, or have one that is unknown. One price pushed to all of them would
        overwrite the variants that have another.

        The products are chosen by a subquery, not listed: one bind parameter per product broke a
        store with more than about 32,766 linked products (asyncpg takes at most 32767).
        """
        # Deferred import: importing this module stays free of services.pricing.
        from services.pricing.ecommerce_push_service import variant_prices_differ

        products_of_this_store = (
            select(ProductIntegrationLink.product_id)
            .where(ProductIntegrationLink.integration_id == integration_id)
            .where(ProductIntegrationLink.sync_enabled)
        )
        stmt = (
            select(ProductIntegrationLink.product_id, ProductIntegrationLink.external_price)
            .join(Integration, ProductIntegrationLink.integration_id == Integration.id)
            .where(ProductIntegrationLink.product_id.in_(products_of_this_store))
            .where(ProductIntegrationLink.sync_enabled)
            .where(Integration.status == IntegrationStatus.ACTIVE)
        )
        result = await self.db.execute(stmt)
        store_prices: dict[UUID, list] = {}
        for product_id, external_price in result.all():
            store_prices.setdefault(product_id, []).append(external_price)
        return {product_id for product_id, prices in store_prices.items() if variant_prices_differ(prices)}

    async def check_product_can_push(
        self,
        product_id: UUID,
        user_id: UUID,
    ) -> dict:
        """
        Check if a product is ready for price push.

        Useful for frontend to show status before attempting push.
        Returns details about what's missing if not ready.
        """
        int_stmt = select(Integration).where(
            Integration.user_id == user_id,
            Integration.status == IntegrationStatus.ACTIVE,
        )
        int_result = await self.db.execute(int_stmt)
        integrations = list(int_result.scalars().all())

        if not integrations:
            return {
                "ready": False,
                "error_code": "NO_ACTIVE_INTEGRATION",
                "message": "No active store connection found.",
                "suggestion": "Connect your WooCommerce or Shopify store first.",
            }

        link_stmt = select(ProductIntegrationLink).where(
            ProductIntegrationLink.product_id == product_id,
            ProductIntegrationLink.integration_id.in_([i.id for i in integrations]),
        )
        link_result = await self.db.execute(link_stmt)
        link = link_result.scalars().first()

        if not link:
            return {
                "ready": False,
                "error_code": "MISSING_INTEGRATION_LINK",
                "message": "Product not linked to store.",
                "suggestion": "Go to Integrations → Your Store → Sync Products",
            }

        if not link.sync_enabled:
            return {
                "ready": False,
                "error_code": "SYNC_DISABLED",
                "message": "Price sync is disabled for this product.",
                "suggestion": "Enable sync in the product's integration settings.",
            }

        integration = next((i for i in integrations if i.id == link.integration_id), None)

        return {
            "ready": True,
            "integration_id": str(link.integration_id),
            "platform": integration.platform.value if integration else None,
            "store_url": integration.store_url if integration else None,
            "external_product_id": link.external_product_id,
            "external_variant_id": link.external_variant_id,
            "last_push_at": link.last_price_push_at.isoformat() if link.last_price_push_at else None,
            "current_external_price": link.external_price,
        }
