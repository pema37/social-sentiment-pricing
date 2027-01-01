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
  product whose items in the store do not share one price is now pushed to none of them
  (VARIANT_PRICES_DIFFER; VARIANT_PRICE_UNKNOWN when only a price is not known, BUG-674).
- push_all_pending_prices no longer returns an exception's text; a decrypt failure logs only
  the exception's type.
- A store that did not take the price is answered with a fixed text per error_code
  (_PUSH_FAILURE_TEXT): the store client's own text (an exception's, such as a connection
  error's, or the store's answer) reached the merchant through POST /integrations/{id}/push-prices.
- The variant check of push_all_pending_prices chooses the store's products by a subquery: one
  bind parameter per product broke a store with more than about 32,766 linked products
  (asyncpg takes at most 32767).
"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from decimal import Decimal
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
from .store_turns import store_turn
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


def _same_price(price: Decimal | float | None, store_price: float | None) -> bool:
    """Whether they differ by less than one cent. No price counts as 0."""
    # As decimals: as floats, 40.00 - 39.99 is just below one cent.
    return abs(Decimal(str(price or 0)) - Decimal(str(store_price or 0))) < Decimal("0.01")


def _variants_differ_answer(error_code: str) -> dict:
    """The answer for each link of a product whose active links do not share one store price."""
    # Deferred import: importing this module stays free of services.pricing.
    from services.pricing.ecommerce_push_service import ONE_PRICE_REFUSALS

    return {"success": False, "error": ONE_PRICE_REFUSALS[error_code], "error_code": error_code}


def _no_price_answer() -> dict:
    """The answer for each link of a product whose price is 0, which no other push takes either."""
    return {"success": False, "error": "This product has no price.", "error_code": "NO_PRICE"}


def _unexpected_error_answer(product_id: UUID, error: Exception) -> dict:
    """The answer for a link whose push raised `error`, which is logged."""
    # The type only: the text of an exception (SQL and its parameters, a store's
    # answer) is neither logged here nor returned.
    logger.error(f"Failed to push price for product {product_id}: {type(error).__name__}")
    return {
        "success": False,
        "error": "Unexpected error while pushing the price to the store",
        "error_code": "UNKNOWN_ERROR",
    }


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
        # As it is now: a bulk push asks again for each link, minutes after it began.
        query = select(Integration).where(Integration.id == integration_id).execution_options(populate_existing=True)
        if user_id:
            query = query.where(Integration.user_id == user_id)

        result = await self.db.execute(query)
        integration = result.scalars().first()

        if not integration:
            raise ValueError("Integration not found")
        if integration.status != IntegrationStatus.ACTIVE:
            raise ValueError("Integration is not active")

        return integration

    @contextlib.asynccontextmanager
    async def _locked_product(self, product_id: UUID) -> AsyncIterator[Product | None]:
        """
        The product as it is now, its row locked as an apply locks it (approval_service._hold_price)
        while its price is pushed, in a turn (store_turns.py). Of a push and an apply the later one
        waits, and starts from the price that the first one set (BUG-1005). The lock ends with this,
        also when the push failed or was not needed.
        """
        async with store_turn(self.db):
            try:
                yield await self.db.get(
                    Product, product_id, populate_existing=True, with_for_update={"key_share": True}
                )
                await self.db.commit()
            except Exception:
                with contextlib.suppress(Exception):  # raises on a connection that was lost
                    await self.db.rollback()
                raise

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
        async with self._locked_product(product_id) as product:
            answer = await self._send_price(
                integration_id, product_id, new_price, user_id, external_variant_id=external_variant_id
            )
            if answer["success"]:
                await self._record_push(product_id, product, [answer.pop("link_id")], new_price)
        return answer

    async def _send_price(
        self,
        integration_id: UUID,
        product_id: UUID,
        new_price: float,
        user_id: UUID | None,
        *,
        external_variant_id: str | None = None,
        link_id: UUID | None = None,
    ) -> dict:
        """
        Ask the store to take the price for one link of the product, which is locked: link_id, else
        the link push_price_to_platform would choose. Its answer; _record_push writes what the store took.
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
        if link_id is not None:
            stmt = stmt.where(ProductIntegrationLink.id == link_id)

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
            if link_id is not None:
                stmt_check = stmt_check.where(ProductIntegrationLink.id == link_id)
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
                # A bulk push names a link: it was there when the push began.
                "error": "This product is no longer linked to your store."
                if link_id
                else "Product not linked to store. Please sync your products first.",
                "error_code": "MISSING_INTEGRATION_LINK",
                "suggestion": "Go to Integrations → Your Store → Sync Products",
            }

        service = SyncService.get_service(integration.platform)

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
            # The caller commits. The store's row is locked after the product's, as in a sync.
            await record_reconnect_required(self.db, integration)
            logger.warning(f"The store credentials of integration {integration_id} cannot be used: reconnect required")
            return {
                "success": False,
                "product_id": str(product_id),
                "error": "The store's saved credentials can't be used any more. Reconnect the store.",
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
            logger.info(
                f"Price pushed to {integration.platform.value}: product={product_id}, "
                f"variant={link.external_variant_id}, price={new_price}"
            )
            return {
                "success": True,
                "product_id": str(product_id),
                "link_id": link.id,
                "external_product_id": link.external_product_id,
                "external_variant_id": link.external_variant_id,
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

            # The store client's text is not returned, and logged without what the store said (logged_as).
            logger.error(
                f"Price push failed for product {product_id}: {response.logged_as or response.error} "
                f"(code: {error_code})"
            )

            return {
                "success": False,
                "product_id": str(product_id),
                "external_product_id": link.external_product_id,
                "external_variant_id": link.external_variant_id,
                "error": _PUSH_FAILURE_TEXT[error_code],
                "error_code": error_code,
                "suggestion": suggestion,
            }

    async def _record_push(
        self, product_id: UUID, product: Product | None, link_ids: list[UUID], new_price: float
    ) -> None:
        """Commit the price that the stores of these links took, which ends the product's lock, and send its event."""
        # Deferred import: importing this module stays free of services.pricing.
        from services.pricing.ecommerce_push_service import record_links_after_commit, write_push_to_links

        now = utc_now()

        # Also update the product's current_price (pricing engine owns this)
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

        # BUG-930: the store has the price. When the links' push data cannot be written, the
        # product's price and its history row are committed without it.
        push = {
            "unrecorded_links": {
                "product_id": product_id,
                "link_ids": link_ids,
                "values": {"last_price_push_at": now, "external_price": new_price, "updated_at": now},
            }
        }
        await self.db.flush()  # the price first: only the links' write may fail without a word
        recorded = await write_push_to_links(self.db, **push["unrecorded_links"])
        await self.db.commit()
        if not recorded:
            await record_links_after_commit(self.db, push)

        if price_change is not None:
            # Deferred import: importing this module stays free of services.pricing.
            from services.pricing.price_events import emit_price_changed

            owner_id, old_price = price_change
            await emit_price_changed(product_id, owner_id, old_price, new_price)

    async def push_all_pending_prices(
        self,
        integration_id: UUID,
        user_id: UUID | None = None,
    ) -> dict:
        """
        Push all products where local price differs from external price.

        FIX: Now iterates over variant-level links, so each variant gets
        pushed individually with the correct external_variant_id.

        pricing-r3-2 (2026-12-11): a product whose items in this store do not share one
        price is pushed to none of them: its links that need a push are counted as failed,
        with error_code VARIANT_PRICES_DIFFER or VARIANT_PRICE_UNKNOWN. Its price in another
        store does not count (BUG-837): this push does not go there.

        What is read at the start only says which products to look at: each is read again, locked,
        when it comes to it (_push_pending_links).

        Returns:
            dict with summary of results
        """
        integration = await self._get_integration(integration_id, user_id)
        store_url = integration.store_url  # a value, as in the rows below: a rollback expires the instances

        stmt = (
            select(
                ProductIntegrationLink.id,
                ProductIntegrationLink.external_variant_id,
                ProductIntegrationLink.external_price,
                Product.id.label("product_id"),
                Product.name,
                Product.current_price,
            )
            .join(Product, ProductIntegrationLink.product_id == Product.id)
            .where(ProductIntegrationLink.integration_id == integration_id)
            .where(ProductIntegrationLink.sync_enabled)
        )
        result = await self.db.execute(stmt)
        links_of: dict[UUID, list] = {}
        for link in result.all():
            links_of.setdefault(link.product_id, []).append(link)

        # Decided before any store is called, from the store prices as they are now.
        variants_differ = await self._products_whose_variant_prices_differ(integration_id)

        pushed = 0
        failed = 0
        skipped = 0
        errors: list[dict] = []
        reconnect: dict | None = None  # the answer for every product, once the credentials cannot be used

        for product_id, links in links_of.items():
            pending = [link.id for link in links if not _same_price(link.current_price, link.external_price)]
            answers: dict[UUID, dict] = {}  # none for a link that has nothing to push
            if product_id in variants_differ:
                answers = dict.fromkeys(pending, _variants_differ_answer(variants_differ[product_id]))
            elif reconnect:
                answers = dict.fromkeys(pending, reconnect)
            elif pending:
                try:
                    answers = await self._push_pending_links(
                        integration_id, product_id, [link.id for link in links], user_id
                    )
                except Exception as e:
                    answers = dict.fromkeys(pending, _unexpected_error_answer(product_id, e))

            for link in links:
                answer = answers.get(link.id)
                if answer is None:
                    skipped += 1
                elif answer["success"]:
                    pushed += 1
                else:
                    failed += 1
                    errors.append(
                        {
                            "product_id": str(product_id),
                            "product_name": link.name,
                            "external_variant_id": link.external_variant_id,
                            "error": answer.get("error"),
                            "error_code": answer.get("error_code"),
                        }
                    )
                    if answer.get("error_code") == CredentialsInvalidError.DEFAULT_MESSAGE:
                        reconnect = answer

        logger.info(f"Price push completed for {store_url}: pushed={pushed}, failed={failed}, skipped={skipped}")

        return {
            "total": pushed + failed + skipped,
            "pushed": pushed,
            "failed": failed,
            "skipped": skipped,
            "errors": errors[:10],
        }

    async def _push_pending_links(
        self, integration_id: UUID, product_id: UUID, link_ids: list[UUID], user_id: UUID | None
    ) -> dict[UUID, dict]:
        """
        Push one product's price, as it is now, to those of the links whose store has another. The
        answer for each of them; none for a link whose store has the price by now.

        All of them under one lock and in one commit: an apply that came between two links would find
        two store prices there, and refuse (VARIANT_PRICES_DIFFER).
        """
        answers: dict[UUID, dict] = {}
        async with self._locked_product(product_id) as product:
            price = float(product.current_price or 0) if product else 0.0
            stmt = select(ProductIntegrationLink.id, ProductIntegrationLink.external_price).where(
                ProductIntegrationLink.integration_id == integration_id,
                ProductIntegrationLink.product_id == product_id,
            )
            store_prices = dict((await self.db.execute(stmt)).tuples().all())
            pending = [
                link_id
                for link_id in link_ids
                if link_id not in store_prices or not _same_price(price, store_prices[link_id])
            ]
            if product and price <= 0:
                return dict.fromkeys(pending, _no_price_answer())
            if pending:
                variants_differ = await self._products_whose_variant_prices_differ(integration_id, product_id)
                if variants_differ:
                    return dict.fromkeys(pending, _variants_differ_answer(variants_differ[product_id]))

            answer: dict = {}
            for link_id in pending:
                # Once the credentials cannot be used, that is the answer for the other links too.
                if answer.get("error_code") != CredentialsInvalidError.DEFAULT_MESSAGE:
                    try:
                        answer = await self._send_price(integration_id, product_id, price, user_id, link_id=link_id)
                    except Exception as e:  # what the links before it took is recorded all the same
                        answer = _unexpected_error_answer(product_id, e)
                answers[link_id] = answer

            # Recorded once all of them took it, as by the other pushes. Links with two store prices
            # would have every later push of the product refused (VARIANT_PRICES_DIFFER).
            taken = [link_id for link_id, answer in answers.items() if answer["success"]]
            if taken and len(taken) == len(pending):
                await self._record_push(product_id, product, taken, price)
        return answers

    async def _products_whose_variant_prices_differ(
        self, integration_id: UUID, only_product: UUID | None = None
    ) -> dict[UUID, str]:
        """
        pricing-r3-2 / audit-r2-1: the products whose items in this store (the links with the sync
        on: those push_all_pending_prices pushes) do not share one store price, or have one that is
        unknown, each with its error_code (one_price_refusal). One price pushed to all of them would
        overwrite the variants that have another.

        Only this store's items: the push goes to no other. With those of the product's other stores
        counted, the store that got a new price first kept it from the next (BUG-837). An applied
        price goes to all of them at once, so EcommercePushService.push_price does compare them.

        No bind parameter per product: a store with more than about 32,766 linked products broke
        on them (asyncpg takes at most 32767).
        """
        # Deferred import: importing this module stays free of services.pricing.
        from services.pricing.ecommerce_push_service import one_price_refusal

        stmt = (
            select(ProductIntegrationLink.product_id, ProductIntegrationLink.external_price)
            .where(ProductIntegrationLink.integration_id == integration_id)
            .where(ProductIntegrationLink.sync_enabled)
        )
        if only_product is not None:
            stmt = stmt.where(ProductIntegrationLink.product_id == only_product)
        result = await self.db.execute(stmt)
        store_prices: dict[UUID, list] = {}
        for product_id, external_price in result.all():
            store_prices.setdefault(product_id, []).append(external_price)
        refusals = {product_id: one_price_refusal(prices) for product_id, prices in store_prices.items()}
        return {product_id: error_code for product_id, error_code in refusals.items() if error_code}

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
