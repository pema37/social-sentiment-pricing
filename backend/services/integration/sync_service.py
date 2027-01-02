# backend/services/integration/sync_service.py

"""
Product Sync Service - PULL operations

Orchestrates syncing products FROM e-commerce platforms TO SSP.
Handles full syncs, incremental syncs, and webhook-triggered updates.

PATCHED (2026-01-28): Bug #6 fix - Added recover_stuck_syncs() method to
handle integrations stuck in 'syncing' status due to worker crashes or
unexpected failures. See SSP_AUDIT_REPORT.md.

PATCHED (2026-02-21): Performance + correctness fixes:
- Batched commits per page instead of per product
- Generic exceptions re-raised from run_sync for caller visibility
- recover_stuck_syncs filters by cutoff in initial query
- _count_linked_products uses COUNT() instead of loading all rows
- Token decryption validated before setting status to 'syncing'

FIXED (2026-03-29): AP-002 — Token validation before sync.
- CredentialsInvalidError imported from .exceptions
- run_sync() calls validate_token_or_raise() before _create_sync_log()
  so a revoked token never puts the integration into sync_status="syncing"
- On 401: integration.status=ERROR, sync_status="idle", reconnect CTA shown

FIXED (2026-12-11, BUG-489): start_integration_sync() starts a full sync in the sync
worker for any route, as POST /integrations/{id}/sync does: one conditional UPDATE claims
the integration (a sync already running refuses the start: SyncAlreadyRunningError), the
sync's IntegrationSyncLog is created, and the task goes to the "sync" queue with its id.
A task the queue does not take is recorded as a failed sync (SyncNotQueuedError), not left
"syncing". POST /product-sync/sync/bulk used to send the task with none of that.
2026-12-14: start_integration_sync(adopt_by_sku=True) for that route only, the merchant's
relink of the store's products: a routine sync never links an existing product by SKU, so
the sync it started linked none of the products without a link.

FIXED (2026-12-23): sync_single_product, what a product webhook runs, stores the product through
ProductSyncHandler, as the full sync does. It had a copy of that code from before 2026-02-21:
- BUG-912: every variant's link got the first variant's price, so the guard that refuses to push
  one price over variants with different ones saw equal prices.
- BUG-642: the link of a variant deleted in the store stayed active until a full sync. A price push
  goes to every active link and fails when one of them does.
- A product whose SKU the merchant already had ended in a 500, and the merchant's SKU was
  overwritten.
- A Shopify product that could not be fetched counted as one that is gone: the webhook was
  answered 200 and the change was lost. A failure that may pass is SyncTemporarilyUnavailable now
  (503: Shopify sends the event again).
"""

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.encryption import decrypt_token
from models.integration import (
    EcommercePlatform,
    Integration,
    IntegrationStatus,
    IntegrationSyncLog,
    ProductIntegrationLink,
)
from services.integration.token_manager import TokenRefreshUnavailableError, get_access_token

from .base import EcommerceService
from .circuit_breaker import CircuitOpenError
from .exceptions import CredentialsInvalidError, ProductFetchError
from .schemas import ExternalProduct
from .shopify_service import ShopifyService
from .stored_credentials import (
    asks_for_a_reconnect,
    credential_reader,
    is_still_synced,
    record_reconnect_required,
)
from .woocommerce_service import WooCommerceService

logger = logging.getLogger(__name__)


def utc_now() -> datetime:
    """Return current UTC time as naive datetime."""
    return datetime.now(UTC)


class SyncError(Exception):
    """Base exception for sync errors"""

    pass


class SyncTemporarilyUnavailable(SyncError):  # noqa: N818 - established public name used by routes and tests
    """Raised when external service is temporarily unavailable"""

    pass


class SyncTimeoutError(SyncError):
    """Raised when sync operation times out"""

    pass


class SyncAlreadyRunningError(SyncError):
    """A sync of the integration is running: start_integration_sync started no second one."""


class SyncNotQueuedError(SyncError):
    """The queue did not take the sync's task: no sync runs (start_integration_sync recorded it as failed)."""


class StoreItemGoneError(SyncError):
    """The store answered that it does not have this item (any more)."""


# What run_sync stores and raises for a failure that is not the sync's own (R8-G, 2026-12-16):
# integration.error_message is shown on the integration card, the log's error_details in the
# sync history. It used to be str(e), whose text can carry SQL, hosts, URLs or a store's answer;
# the same text as the worker's (workers/tasks/sync_tasks.py SYNC_FAILED_MESSAGE).
SYNC_FAILED_MESSAGE = (
    "The sync stopped because of an unexpected error. Try again; if it keeps failing, contact support."
)
CREDENTIALS_UNREADABLE_MESSAGE = "The store's saved credentials could not be read. Reconnect the store."
SERVICE_UNAVAILABLE_MESSAGE = "Service temporarily unavailable"


def _database_refused_the_data(error: Exception) -> bool:
    """
    True for a database error that the same data meets again: a constraint it breaks or a value the
    column cannot hold (SQLSTATE classes 23 and 22). The code is looked at too: SQLAlchemy 2.0.50
    still raised a plain DBAPIError for the second kind from asyncpg, and 2.0.59 a DataError.
    """
    from sqlalchemy.exc import DataError, DBAPIError, IntegrityError  # see start_integration_sync

    if isinstance(error, IntegrityError | DataError):
        return True
    return isinstance(error, DBAPIError) and str(getattr(error.orig, "sqlstate", None))[:2] in ("22", "23")


class SyncService:
    """
    Orchestrates product synchronization FROM e-commerce platforms.

    For pushing prices TO platforms, see PricePushService.
    """

    _services: dict[EcommercePlatform, EcommerceService] = {}
    SYNC_TIMEOUT_SECONDS = 300
    ITEM_TIMEOUT_SECONDS = 30  # For one item, while a merchant waits (read_item_prices)
    STUCK_SYNC_TIMEOUT_MINUTES = 15  # If syncing for longer than this, it's stuck

    def __init__(self, db: AsyncSession):
        self.db = db

    @classmethod
    def get_service(cls, platform: EcommercePlatform) -> EcommerceService:
        """Get the appropriate e-commerce service (cached)."""
        if platform not in cls._services:
            if platform == EcommercePlatform.SHOPIFY:
                cls._services[platform] = ShopifyService()
            elif platform == EcommercePlatform.WOOCOMMERCE:
                cls._services[platform] = WooCommerceService()
            else:
                raise ValueError(f"Unsupported platform: {platform}")
        return cls._services[platform]

    # ─── Stuck sync recovery (Bug #6 fix) ────────────────────────

    async def recover_stuck_syncs(self, user_id: UUID | None = None) -> int:
        """
        Recover integrations stuck in 'syncing' status.

        This handles cases where:
        - Celery worker crashed mid-sync
        - Database commit failed after sync completed
        - Process was killed unexpectedly
        - Network timeout wasn't properly caught

        Args:
            user_id: Optional - only recover syncs for specific user

        Returns:
            Number of integrations recovered
        """
        cutoff = utc_now() - timedelta(minutes=self.STUCK_SYNC_TIMEOUT_MINUTES)

        # FIX: Filter by cutoff in initial query to avoid loading integrations
        # that just started syncing moments ago
        stmt = select(Integration).where(
            Integration.sync_status == "syncing",
            Integration.updated_at < cutoff,
        )
        if user_id:
            stmt = stmt.where(Integration.user_id == user_id)
        # Locked until the commit, in the order of the ids, and read again: the text depends on what
        # the store says by now
        stmt = stmt.order_by(Integration.id).with_for_update(key_share=True).execution_options(populate_existing=True)

        result = await self.db.execute(stmt)
        integrations = result.scalars().all()

        recovered = 0
        for integration in integrations:
            # Check if there's a sync log that's been "in progress" too long
            log_stmt = (
                select(IntegrationSyncLog)
                .where(IntegrationSyncLog.integration_id == integration.id)
                .where(IntegrationSyncLog.completed_at.is_(None))
                .where(IntegrationSyncLog.started_at < cutoff)
                .order_by(IntegrationSyncLog.started_at.desc())
                .limit(1)
            )
            log_result = await self.db.execute(log_stmt)
            stuck_log = log_result.scalars().first()

            if stuck_log:
                now = utc_now()

                stuck_log.success = False
                stuck_log.error_details = (
                    f"Sync timed out after {self.STUCK_SYNC_TIMEOUT_MINUTES} minutes "
                    f"(recovered by cleanup task at {now.isoformat()})"
                )
                stuck_log.completed_at = now
                stuck_log.duration_seconds = (now - stuck_log.started_at).total_seconds()
                self.db.add(stuck_log)

                integration.sync_status = "error"
                if is_still_synced(integration) and not asks_for_a_reconnect(integration):
                    integration.error_message = "Sync was interrupted. Please try again."
                self.db.add(integration)

                recovered += 1
                logger.warning(
                    f"Recovered stuck sync for integration {integration.id} "
                    f"({integration.store_url}) - was syncing for "
                    f"{(now - stuck_log.started_at).total_seconds():.0f} seconds"
                )
            else:
                # No stuck log found, but integration is still 'syncing' past cutoff.
                # Could be a race condition or a log that was never created.
                recent_log_stmt = (
                    select(IntegrationSyncLog)
                    .where(IntegrationSyncLog.integration_id == integration.id)
                    .order_by(IntegrationSyncLog.started_at.desc())
                    .limit(1)
                )
                recent_result = await self.db.execute(recent_log_stmt)
                recent_log = recent_result.scalars().first()

                if not recent_log or (recent_log.completed_at is not None):
                    integration.sync_status = "error"
                    if is_still_synced(integration) and not asks_for_a_reconnect(integration):
                        integration.error_message = "Sync status was inconsistent. Please try again."
                    self.db.add(integration)
                    recovered += 1
                    logger.warning(
                        f"Recovered inconsistent sync status for integration {integration.id} ({integration.store_url})"
                    )

        if recovered > 0:
            await self.db.commit()
            logger.info(f"Recovered {recovered} stuck sync(s)")

        return recovered

    async def get_stuck_syncs(self, user_id: UUID | None = None) -> list[dict]:
        """
        Get list of integrations currently stuck in 'syncing' status.

        Useful for diagnostics and admin dashboards.
        """
        cutoff = utc_now() - timedelta(minutes=self.STUCK_SYNC_TIMEOUT_MINUTES)

        stmt = select(Integration).where(
            Integration.sync_status == "syncing",
            Integration.updated_at < cutoff,
        )
        if user_id:
            stmt = stmt.where(Integration.user_id == user_id)

        result = await self.db.execute(stmt)
        integrations = result.scalars().all()

        stuck = []
        for integration in integrations:
            log_stmt = (
                select(IntegrationSyncLog)
                .where(IntegrationSyncLog.integration_id == integration.id)
                .where(IntegrationSyncLog.completed_at.is_(None))
                .order_by(IntegrationSyncLog.started_at.desc())
                .limit(1)
            )
            log_result = await self.db.execute(log_stmt)
            sync_log = log_result.scalars().first()

            if sync_log and sync_log.started_at < cutoff:
                stuck.append(
                    {
                        "integration_id": str(integration.id),
                        "store_url": integration.store_url,
                        "platform": (
                            integration.platform.value
                            if hasattr(integration.platform, "value")
                            else str(integration.platform)
                        ),
                        "started_at": sync_log.started_at.isoformat(),
                        "stuck_for_minutes": ((utc_now() - sync_log.started_at).total_seconds() / 60),
                        "sync_log_id": str(sync_log.id),
                    }
                )

        return stuck

    # ─── Single-product sync (webhook-triggered) ────────────────

    async def sync_single_product(
        self,
        integration_id: UUID,
        external_product_id: str,
        action: str = "update",
        product: ExternalProduct | None = None,
    ) -> ProductIntegrationLink | None:
        """Sync a single product triggered by a webhook event.

        Stored by the full sync's rules (ProductSyncHandler), but for one: base_price stays as it
        is. The store sends this event after each price push of the app's own too, and following
        it would make every pushed price the base price within seconds.

        Args:
            integration_id: The integration that received the webhook
            external_product_id: External platform product ID
            action: "create", "update", or "delete"
            product: the product, when the event carried it; without it the store is asked

        An integration in ERROR is processed as an active one, and stays in ERROR: whether its
        store answers again is for the health poll, a full sync or a new connection to say.

        Returns:
            One of the product's active links (for "delete", one of those turned off), or None:
            the store does not have the product, or it was skipped as a full sync skips it

        Raises:
            SyncTemporarilyUnavailable: the store could not be asked; the same event later may work
        """
        integration = await self._get_integration(integration_id, user_id=None, reactivate=False)

        if action == "delete":
            stmt = select(ProductIntegrationLink).where(
                ProductIntegrationLink.integration_id == integration.id,
                ProductIntegrationLink.external_product_id == external_product_id,
                ProductIntegrationLink.sync_enabled,
            )
            result = await self.db.execute(stmt)
            links = result.scalars().all()
            for link in links:
                link.sync_enabled = False
                link.updated_at = utc_now()
                self.db.add(link)
            forgotten = False
            if integration.platform == EcommercePlatform.SHOPIFY:  # WooCommerce can restore it from its trash
                from .unlinked_items import forget_store_product  # not at the top: see start_integration_sync

                await self.db.flush()
                forgotten = await forget_store_product(self.db, integration.id, external_product_id)
            if links or forgotten:
                await self.db.commit()
            return links[0] if links else None

        if product is None:
            product = await self._fetch_single_product(integration, external_product_id)
        if product is None or not await self._store_single_product(integration, product):
            return None
        await self.db.commit()

        stmt = select(ProductIntegrationLink).where(
            ProductIntegrationLink.integration_id == integration.id,
            ProductIntegrationLink.external_product_id == product.id,
            ProductIntegrationLink.sync_enabled,
        )
        result = await self.db.execute(stmt)
        return result.scalars().first()

    async def _fetch_single_product(self, integration: Integration, external_product_id: str) -> ExternalProduct | None:
        """
        The product as the store has it now. None when the store does not have it (or has it in its
        trash), or cannot be asked for a reason that the same event would meet again (credentials
        it refuses, an answer that cannot be read): Shopify deletes a subscription after eight
        failed deliveries in a row, so only what may pass (SyncTemporarilyUnavailable) is an error
        to it. Saved credentials that cannot be read set the store to ERROR, as one to reconnect.
        """
        try:
            product = await self._read_single_product(integration, external_product_id)
        except (ProductFetchError, TokenRefreshUnavailableError, CredentialsInvalidError, ValueError) as exc:
            if isinstance(exc, TokenRefreshUnavailableError) or getattr(exc, "temporary", False):
                raise SyncTemporarilyUnavailable(SERVICE_UNAVAILABLE_MESSAGE) from exc
            logger.error(
                "Product %s of integration %s could not be fetched (%s)",
                external_product_id,
                integration.id,
                exc if isinstance(exc, ProductFetchError) else type(exc).__name__,
            )
            return None
        if product is None:
            logger.warning(
                f"Product {external_product_id} not found on {integration.platform} for integration {integration.id}"
            )
        return product

    async def _read_single_product(
        self, integration: Integration, external_product_id: str, *, timeout: float | None = None
    ) -> ExternalProduct | None:
        """
        One request for the product, with the store's saved credentials. None when the store does not
        have it. Anything else is raised: ProductFetchError, what get_access_token raises, TimeoutError
        after `timeout` seconds. Credentials that cannot be read set the store to ERROR first.
        """
        await self.db.commit()  # the connection goes back to the pool while the store answers (BUG-726)
        try:
            async with asyncio.timeout(timeout):
                return await self.get_service(integration.platform).fetch_single_product(
                    store_url=integration.store_url,
                    access_token=await get_access_token(
                        self.db, integration, decrypt=credential_reader(integration, decrypt_token)
                    ),
                    external_product_id=external_product_id,
                    raise_on_failure=True,
                )
        except CredentialsInvalidError:
            await record_reconnect_required(self.db, integration)
            await self.db.commit()
            raise

    async def read_item_prices(
        self, integration: Integration, external_product_id: str, external_variant_id: str | None, product_id: UUID
    ) -> dict[str | None, tuple[float | None, float | None]] | None:
        """
        The price and the compare-at price of one store item, under its variant's id, for a link to the
        product that the merchant makes by hand (BUG-674). None when they are not to be had now: the store
        is not active, or it cannot be asked, or does not answer in time. The next sync reads them then.

        Those of the item's other variants instead, which are to be linked in its place, when Shopify has
        none of the variants any more that the merchant unlinked from the product (made_again).

        Raises:
            StoreItemGoneError: the store does not have the item, or the item not this variant. Shopify
                deletes for good, so the merchant's note about the item goes too (unlinked_items);
                WooCommerce can restore it from its trash
        """
        if integration.status != IntegrationStatus.ACTIVE:
            return None
        item = (external_product_id, external_variant_id)
        on_shopify = integration.platform == EcommercePlatform.SHOPIFY
        # Shopify answers with all of a product's variants, WooCommerce has a variation at its own address
        asked_for = external_product_id if on_shopify else WooCommerceService._priced_item(*item)
        try:
            product = None
            if re.fullmatch(r"\d+(/variations/\d+)?", asked_for, re.ASCII):  # else no store has it: ids are numbers
                product = await self._read_single_product(integration, asked_for, timeout=self.ITEM_TIMEOUT_SECONDS)
        except (
            ProductFetchError,
            TokenRefreshUnavailableError,
            CredentialsInvalidError,
            CircuitOpenError,
            TimeoutError,
            ValueError,
        ) as exc:
            logger.warning(
                "No price now for product %s of integration %s (%s)",
                external_product_id,
                integration.id,
                exc if isinstance(exc, ProductFetchError) else type(exc).__name__,
            )
            return None

        priced = product
        if product is not None and on_shopify and external_variant_id is not None:
            priced = next((variant for variant in product.variants or [] if variant.id == external_variant_id), None)
            if priced is None and not (product.variants and product.variants_complete):
                return None  # the answer may lack variants
        if priced is not None:
            return {external_variant_id: (priced.price, priced.compare_at_price)}

        if on_shopify:
            # Not at the top: see start_integration_sync
            from .unlinked_items import forget_items, forget_store_product, made_again

            if product is None:
                await forget_store_product(self.db, integration.id, external_product_id)
            else:
                new = {variant.id: (variant.price, variant.compare_at_price) for variant in product.variants}
                if await made_again(self.db, integration.id, item, product_id, new):
                    return new
                await forget_items(self.db, integration.id, lambda noted: noted[:2] == item)
            await self.db.commit()
        raise StoreItemGoneError(f"product {external_product_id} is not in the store of integration {integration.id}")

    async def _store_single_product(self, integration: Integration, product: ExternalProduct) -> bool:
        """
        Store the product and its links (not committed). False when nothing is stored for it: it is
        one that a full sync skips (its SKU belongs to another product, see
        ProductSyncHandler._refuse_adoption), or the database refuses it as it is. Neither is an
        error to the webhook: the same delivery again would end the same way.
        """
        from .handlers.product_sync_handler import ProductSkippedError, ProductSyncHandler, StoredMeanwhileError
        from .repositories.link_repo import LinkRepository
        from .repositories.product_repo import ProductRepository

        link_repo = LinkRepository(self.db)
        handler = ProductSyncHandler(self.db, ProductRepository(self.db), link_repo, updates_base_price=False)
        for last_try in (False, True):
            try:
                async with self.db.begin_nested():
                    await handler.upsert_product(integration, product)
                    link_repo.turn_off(await handler.links_of_missing_variants(integration, [product]))
                return True
            except ProductSkippedError as skipped:
                if isinstance(skipped, StoredMeanwhileError) and not last_try:
                    continue  # the race below, noticed before the database had to refuse anything
                logger.warning(
                    "Store product %s of integration %s skipped (%s)", product.id, integration.id, skipped.reason
                )
                return False
            except Exception as exc:
                if not _database_refused_the_data(exc):
                    raise
                # The first time it may be a race: a store sends "created" and "updated" together for
                # a new product, and the other delivery stored it meanwhile. Now it is found.
                if last_try:
                    logger.error(
                        "Store product %s of integration %s could not be saved (%s)",
                        product.id,
                        integration.id,
                        type(exc).__name__,
                    )
        return False

    # ─── Main sync orchestration ─────────────────────────────────

    async def run_sync(
        self,
        integration_id: UUID,
        sync_type: str = "full",
        user_id: UUID | None = None,
    ) -> IntegrationSyncLog:
        """Run a product sync with timeout protection."""
        integration = await self._get_integration(integration_id, user_id)

        # Step 1: Validate decryption — catches missing/sentinel tokens before
        # setting sync_status = "syncing".
        try:
            access_token = await get_access_token(self.db, integration, decrypt=decrypt_token)
        except Exception as e:
            # The type only, and a fixed text (R8-G): the exception's text is not the merchant's.
            logger.error("Token decryption failed for integration %s (%s)", integration_id, type(e).__name__)
            raise SyncError(CREDENTIALS_UNREADABLE_MESSAGE) from e

        # Step 2 (AP-002): Validate the token is still accepted by Shopify BEFORE
        # setting sync_status = "syncing". A revoked token decrypts fine but
        # returns 401 on the first API call. Without this check, the integration
        # gets stuck in sync_status="syncing" until recover_stuck_syncs fires.
        # With this check: status=ERROR, sync_status="idle", reconnect CTA shown.
        if integration.platform == EcommercePlatform.SHOPIFY:
            service = self.get_service(integration.platform)
            try:
                await service.validate_token_or_raise(
                    store_url=integration.store_url,
                    access_token=access_token,
                    integration_id=str(integration_id),
                )
            except CredentialsInvalidError as exc:
                integration.status = IntegrationStatus.ERROR
                integration.error_message = CredentialsInvalidError.DEFAULT_MESSAGE
                integration.sync_status = "idle"
                self.db.add(integration)
                await self.db.commit()
                raise SyncError(CredentialsInvalidError.DEFAULT_MESSAGE) from exc

        sync_log = await self._create_sync_log(integration, sync_type)

        try:
            counts = await asyncio.wait_for(
                self._sync_products(integration, sync_type),
                timeout=self.SYNC_TIMEOUT_SECONDS,
            )
            await self._finalize_success(integration, sync_log, counts)

        except TimeoutError as exc:
            error_msg = f"Sync timed out after {self.SYNC_TIMEOUT_SECONDS} seconds"
            logger.error(f"{error_msg} for integration {integration_id}")
            await self._finalize_failure(integration, sync_log, error_msg)
            raise SyncTimeoutError(error_msg) from exc

        except CircuitOpenError as e:
            logger.warning(f"Sync blocked by circuit breaker: {integration.store_url}")
            await self._finalize_failure(integration, sync_log, SERVICE_UNAVAILABLE_MESSAGE)
            raise SyncTemporarilyUnavailable(SERVICE_UNAVAILABLE_MESSAGE) from e

        except Exception as e:
            # Stored and raised: the sync's own SyncError text (written for the merchant), else a
            # fixed one; logged by type only (R8-G). It was str(e) of any exception.
            message = str(e) if isinstance(e, SyncError) and str(e) else SYNC_FAILED_MESSAGE
            logger.error("Sync failed for integration %s (%s)", integration_id, type(e).__name__)
            await self._finalize_failure(integration, sync_log, message)
            raise SyncError(message) from e

        return sync_log

    async def _get_integration(
        self, integration_id: UUID, user_id: UUID | None, *, reactivate: bool = True
    ) -> Integration:
        """Fetch and validate integration. reactivate=False leaves one in ERROR as it is."""
        query = select(Integration).where(Integration.id == integration_id)
        if user_id:
            query = query.where(Integration.user_id == user_id)

        result = await self.db.execute(query)
        integration = result.scalars().first()

        if not integration:
            raise ValueError("Integration not found")
        if integration.status not in (IntegrationStatus.ACTIVE, IntegrationStatus.ERROR):
            raise ValueError("Integration is not active")
        # Reset error status so sync can proceed — validate_token_or_raise()
        # in run_sync() will flip back to ERROR if the token is actually revoked.
        if reactivate and integration.status == IntegrationStatus.ERROR:
            integration.status = IntegrationStatus.ACTIVE
            self.db.add(integration)
            await self.db.commit()

        return integration

    async def _create_sync_log(self, integration: Integration, sync_type: str) -> IntegrationSyncLog:
        """Create initial sync log and update integration status."""
        sync_log = IntegrationSyncLog(
            integration_id=integration.id,
            sync_type=sync_type,
            started_at=utc_now(),
        )
        self.db.add(sync_log)

        integration.sync_status = "syncing"
        self.db.add(integration)
        await self.db.commit()

        return sync_log

    async def _finalize_success(
        self,
        integration: Integration,
        sync_log: IntegrationSyncLog,
        counts: tuple[int, int, int],
    ) -> None:
        """Finalize a successful sync."""
        created, updated, deleted = counts
        now = utc_now()

        sync_log.success = True
        sync_log.products_created = created
        sync_log.products_updated = updated
        sync_log.products_deleted = deleted
        sync_log.completed_at = now
        sync_log.duration_seconds = (now - sync_log.started_at).total_seconds()

        integration.sync_status = "idle"
        integration.last_sync_at = now
        integration.products_synced = await self._count_linked_products(integration.id)
        integration.error_message = None

        self.db.add(sync_log)
        self.db.add(integration)
        await self.db.commit()
        await self.db.refresh(sync_log)

        logger.info(
            f"Sync completed for {integration.store_url}: created={created}, updated={updated}, deleted={deleted}"
        )

    async def _finalize_failure(
        self,
        integration: Integration,
        sync_log: IntegrationSyncLog,
        error: str,
    ) -> None:
        """Finalize a failed sync."""
        now = utc_now()

        sync_log.success = False
        sync_log.error_details = error
        sync_log.completed_at = now
        sync_log.duration_seconds = (now - sync_log.started_at).total_seconds()

        integration.sync_status = "error"
        integration.error_message = error

        self.db.add(sync_log)
        self.db.add(integration)
        await self.db.commit()
        await self.db.refresh(sync_log)

    # ─── Product sync logic ──────────────────────────────────────

    async def _sync_products(self, integration: Integration, sync_type: str) -> tuple[int, int, int]:
        """Fetch products from platform and sync to database.

        Commits are batched per page (100 products) for performance,
        not per individual product/variant.
        """
        service = self.get_service(integration.platform)
        # Token already validated in run_sync, safe to decrypt again
        access_token = await get_access_token(self.db, integration, decrypt=decrypt_token)

        created, updated, deleted = 0, 0, 0
        seen_link_keys: set = set()
        cursor = integration.sync_cursor if sync_type == "incremental" else None

        has_more = True
        while has_more:
            result = await service.fetch_products(
                store_url=integration.store_url,
                access_token=access_token,
                cursor=cursor,
                limit=100,
            )

            if not result.success:
                # result.error is one of the store client's fixed texts (shopify_products,
                # woocommerce_service; R8-G): the merchant reads it.
                raise SyncError(f"Failed to fetch products: {result.error}")

            for external_product in result.products:
                if external_product.variants:
                    for variant in external_product.variants:
                        seen_link_keys.add((external_product.id, variant.id))
                else:
                    seen_link_keys.add((external_product.id, None))

                c, u = await self._upsert_product(integration, external_product)
                created += c
                updated += u

            # Single commit per page
            cursor = result.next_cursor
            has_more = result.has_more
            integration.sync_cursor = cursor
            self.db.add(integration)
            await self.db.commit()

        if sync_type == "full":
            if seen_link_keys:
                deleted = await self._handle_deletions(integration, seen_link_keys)
            else:
                # A full fetch that returns nothing is far more likely a bad
                # fetch (wrong shop, scope, query) than a store that deleted
                # everything. Disabling every link on that evidence makes all
                # products show as "not found", so fail the sync instead.
                linked = await self._count_linked_products(integration.id)
                if linked > 0:
                    raise SyncError(
                        f"The store returned no products, but {linked} store items (each variant of a product is one) "
                        "are linked. Nothing was unlinked. Check the store connection and try again."
                    )

        return created, updated, deleted

    async def _upsert_product(self, integration: Integration, external_product: ExternalProduct) -> tuple[int, int]:
        """Store one product by ProductSyncHandler's rules; (0, 0) for one it skips (it logs why)."""
        from .handlers.product_sync_handler import ProductSyncHandler
        from .repositories.link_repo import LinkRepository
        from .repositories.product_repo import ProductRepository

        handler = ProductSyncHandler(self.db, ProductRepository(self.db), LinkRepository(self.db))
        created, updated, _ = await handler.upsert_products(integration, [external_product])
        return created, updated

    async def _handle_deletions(self, integration: Integration, seen_link_keys: set) -> int:
        """Handle products/variants deleted from external platform."""
        stmt = select(ProductIntegrationLink).where(
            ProductIntegrationLink.integration_id == integration.id,
            ProductIntegrationLink.sync_enabled,
        )
        result = await self.db.execute(stmt)
        links = result.scalars().all()

        deleted = 0
        for link in links:
            key = (link.external_product_id, link.external_variant_id)
            if key not in seen_link_keys:
                link.sync_enabled = False
                link.updated_at = utc_now()
                self.db.add(link)
                deleted += 1

        if deleted > 0:
            await self.db.commit()
            logger.info(f"Disabled sync for {deleted} deleted products/variants")

        return deleted

    async def _count_linked_products(self, integration_id: UUID) -> int:
        """Count active linked products using COUNT() — not loading all rows."""
        stmt = select(func.count(ProductIntegrationLink.id)).where(
            ProductIntegrationLink.integration_id == integration_id,
            ProductIntegrationLink.sync_enabled,
        )
        result = await self.db.execute(stmt)
        return result.scalar() or 0


# ─── Starting a full sync in the worker (BUG-489) ────────────

# What the merchant reads when start_integration_sync starts nothing.
SYNC_ALREADY_RUNNING_MESSAGE = "Sync already in progress"
SYNC_NOT_QUEUED_MESSAGE = "The sync could not be started. Try again in a few minutes."


async def start_integration_sync(
    db: AsyncSession,
    integration: Integration,
    user_id: UUID | str,
    *,
    adopt_by_sku: bool = False,
    confirm_missing: int | None = None,
) -> str:
    """
    Start a full product sync of `integration` in the sync worker, and return the id of its
    IntegrationSyncLog (the task's sync_log_id).

    What POST /integrations/{id}/sync (trigger_sync) does, for every route that starts one:
      1. Claims the integration with one conditional UPDATE: sync_status becomes "syncing"
         where it is anything else. Of two requests at once, the second one's UPDATE finds
         "syncing" and changes nothing (on Postgres it waits for the first one's commit, then
         reads the row again), so it raises SyncAlreadyRunningError and starts nothing. A check
         of the row as loaded, then a write, let both through: two full syncs of one store.
      2. Creates the sync's IntegrationSyncLog (full, started now) in the same transaction and
         commits: recover_stuck_syncs has its anchor, and the task closes this log, by its id.
      3. Sends sync_integration_products to the "sync" queue with the log's id (sync_log_id).

    adopt_by_sku (2026-12-14): only for a sync the merchant started to relink the store's
    products (POST /product-sync/sync/bulk). The task then links each item of the store to the
    merchant's existing product with the same SKU (ProductSyncHandler._refuse_adoption: never
    through a SKU made from a WooCommerce store's id, nor a product actively linked to another
    store; one made from a Shopify id may, BUG-573), products the merchant unlinked included, and
    imports the items of products they deleted again: the notes about those go in the same
    transaction as the claim (BUG-657). A routine sync never does, by the owner's decision
    (round 2b), and skips such items. The key is sent only when True: a routine start sends
    the task exactly as trigger_sync does.

    confirm_missing (BUG-574): how many linked store items the merchant has said are gone from the
    store (ProductSyncHandler.sync_all_products). Sent only when given, too.

    The caller checks first that the integration is the user's and may be synced (ACTIVE or
    ERROR), and passes the user's id for the task. A refused start writes nothing; its session
    is left as it was (no rollback, which would expire the caller's loaded objects).

    When the queue does not take the task (apply_async raises, e.g. the broker is down), no
    sync runs, and the integration is not left "syncing" until recover_stuck_syncs (15
    minutes). The attempt is recorded as a failed sync instead: sync_status "error",
    error_message (kept for a store in ERROR: its reconnect text) and the log's error_details
    SYNC_NOT_QUEUED_MESSAGE, the log closed; then SyncNotQueuedError is raised, chaining
    nothing. The next start can go ahead at once. Only the exception's type is logged, and no
    exception chains it: a broker error can carry its URL. If apply_async raised although the
    message did reach the broker, the sync still runs and records its real outcome on this
    log (its handlers close it by id); meanwhile the integration does not read "syncing".
    """
    # Here, not at the top: tests/test_sync_service.py imports this module over a stand-in
    # sqlalchemy that has nothing but func, and over stand-in models.
    from sqlalchemy import update
    from sqlalchemy.orm.attributes import set_committed_value

    # Before anything is written: a task that cannot be imported is not claimed for.
    from workers.tasks.sync_tasks import sync_integration_products

    from .unlinked_items import forget_deleted_products

    now = utc_now()
    claim = (
        update(Integration)
        .where(Integration.id == integration.id, Integration.sync_status.is_distinct_from("syncing"))
        .values(sync_status="syncing", updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if (await db.execute(claim)).rowcount != 1:
        raise SyncAlreadyRunningError(SYNC_ALREADY_RUNNING_MESSAGE)

    sync_log = IntegrationSyncLog(integration_id=integration.id, sync_type="full", started_at=now)
    sync_log_id = str(sync_log.id)  # made on construction (uuid4)
    db.add(sync_log)
    if adopt_by_sku:
        await forget_deleted_products(db, integration.id)
    await db.commit()
    # The caller's object says what the row says, without a second UPDATE.
    set_committed_value(integration, "sync_status", "syncing")

    task_kwargs: dict[str, str | bool | int] = {"sync_log_id": sync_log_id}
    if adopt_by_sku:
        task_kwargs["adopt_by_sku"] = True
    if confirm_missing is not None:
        task_kwargs["confirm_missing"] = confirm_missing
    queued = False
    try:
        # apply_async waits for Redis: 30 s when Redis takes the connection and never answers. In a
        # thread, the API answers its other requests meanwhile. ignore_result: Celery would first
        # subscribe to the task's result, which nothing reads (the sync's log says how it ended),
        # and that alone took 20 s with Redis down and 11 minutes with a silent one (BUG-946).
        await asyncio.to_thread(
            sync_integration_products.apply_async,
            args=[str(integration.id), str(user_id)],
            kwargs=task_kwargs,
            queue="sync",
            ignore_result=True,
        )
        queued = True
    except Exception as exc:
        logger.error(
            "Product sync of integration %s could not be queued (%s): recording it as failed",
            integration.id,
            type(exc).__name__,
        )
        try:
            await _record_unqueued_sync(db, integration, sync_log)
        except Exception as record_exc:
            # The claim stays then: recover_stuck_syncs closes the open log and resets the status.
            logger.error(
                "The unqueued sync of integration %s could not be recorded (%s): recover_stuck_syncs will release it",
                integration.id,
                type(record_exc).__name__,
            )
    if not queued:
        # Raised here, after the except block, and from None: no __cause__ or __context__ leads
        # to the broker's exception, whose text can carry the broker URL with its credentials.
        # Sentry captures the route's 5xx HTTPException with its chain (R4-C review, R8-G).
        raise SyncNotQueuedError(SYNC_NOT_QUEUED_MESSAGE) from None

    logger.info("Product sync of integration %s queued (sync log %s)", integration.id, sync_log_id)
    return sync_log_id


async def _record_unqueued_sync(db: AsyncSession, integration: Integration, sync_log: IntegrationSyncLog) -> None:
    """
    Record a start whose task the queue did not take as a failed sync: the integration gets
    sync_status "error" and SYNC_NOT_QUEUED_MESSAGE, only while it is still "syncing" (nothing
    but recover_stuck_syncs changes it meanwhile), and the sync's log is closed as failed with
    the same text.

    A store in ERROR (its credentials refused) keeps its error_message (2026-12-16, R8-G): that
    text tells the merchant to reconnect the store, and the store's card offers the reconnect
    with it. Nothing was synced, so it still holds; the log says why this start failed.
    Only a text is kept: a store in ERROR whose error_message is empty gets
    SYNC_NOT_QUEUED_MESSAGE, so sync_status "error" never stands without a message, and the
    card, which shows its reconnect button beside the message only, still offers it. (A sync that
    succeeds clears the text, and since 2026-12-23 sets the store ACTIVE again when it has a
    real token: workers/tasks/sync_tasks.py _reactivate_after_success.)

    A store that is no longer synced keeps what it says, whatever that is (is_still_synced, BUG-1128):
    the queue can take half a minute to refuse, and the app may be uninstalled meanwhile.
    """
    from sqlalchemy import and_, case, or_, update  # see start_integration_sync
    from sqlalchemy.orm.attributes import set_committed_value

    now = utc_now()
    # The caller's object, read before the commit.
    keeps_its_text = integration.status == IntegrationStatus.ERROR and bool(integration.error_message)
    await db.execute(
        update(Integration)
        .where(Integration.id == integration.id, Integration.sync_status == "syncing")
        .values(
            sync_status="error",
            error_message=case(
                (
                    or_(
                        Integration.status.not_in([IntegrationStatus.ACTIVE, IntegrationStatus.ERROR]),
                        and_(
                            Integration.status == IntegrationStatus.ERROR,
                            Integration.error_message.is_not(None),
                            Integration.error_message != "",
                        ),
                    ),
                    Integration.error_message,
                ),
                else_=SYNC_NOT_QUEUED_MESSAGE,
            ),
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    sync_log.success = False
    sync_log.completed_at = now
    sync_log.duration_seconds = (now - sync_log.started_at).total_seconds()
    sync_log.error_details = SYNC_NOT_QUEUED_MESSAGE
    db.add(sync_log)
    await db.commit()
    set_committed_value(integration, "sync_status", "error")
    if not keeps_its_text:
        set_committed_value(integration, "error_message", SYNC_NOT_QUEUED_MESSAGE)


# ─── Background task functions ───────────────────────────────


async def run_product_sync(db: AsyncSession, integration_id: UUID, sync_type: str = "full") -> IntegrationSyncLog:
    """Background task function for running product sync."""
    sync_service = SyncService(db)
    return await sync_service.run_sync(integration_id=integration_id, sync_type=sync_type)


async def recover_stuck_syncs_async(db: AsyncSession) -> int:
    """
    Background task function for recovering stuck syncs.

    Should be called by Celery beat every 5 minutes.

    Returns:
        Number of syncs recovered
    """
    sync_service = SyncService(db)
    return await sync_service.recover_stuck_syncs()
