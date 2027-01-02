# backend/workers/tasks/sync_verification_tasks.py

"""
Sync Verification Tasks - Periodic checks for price drift between ActualPrice and e-commerce platforms.

These tasks detect when prices become out of sync due to:
- Manual edits in WooCommerce/Shopify
- Failed price pushes that weren't detected
- Third-party apps modifying prices
- Webhook failures

IMPORTANT: Each task creates its own database session to avoid event loop
conflicts when running in Celery's forked worker processes.

PATCHED (2026-01-28): Bug #6 fix - Added recover_stuck_syncs task to handle
integrations stuck in 'syncing' status. See SSP_AUDIT_REPORT.md.

ADDED (2026-03-13): check_all_integration_health task.
Polls health of every ACTIVE and ERROR integration every 30 minutes.
Writes status back to DB so the frontend diagnostic panel and init_oauth
always see the real connection state without waiting for a manual check.

Wire into Celery Beat schedule (celery_app.py or equivalent):
    "check-integration-health": {
        "task": "workers.tasks.sync_verification_tasks.check_all_integration_health",
        "schedule": crontab(minute="*/30"),
    },
"""

import asyncio
import contextlib
import random
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic
from uuid import UUID

import redis
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import and_, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlmodel import select

from core.config import settings
from core.encryption import decrypt_token
from core.logging import get_logger
from models.integration import (
    EcommercePlatform,
    Integration,
    IntegrationStatus,
    IntegrationSyncLog,
    ProductIntegrationLink,
)
from models.product import Product
from services.integration.connection_health import record_connection_status, record_unreadable_credentials
from services.integration.exceptions import CredentialsInvalidError
from services.integration.schemas import ConnectionStatus, ExternalProduct
from services.integration.shopify_service import ShopifyService
from services.integration.store_currency import currency_code, note_store_currency, store_currency
from services.integration.stored_credentials import (
    asks_for_a_reconnect,
    credential_reader,
    is_still_synced,
    record_reconnect_required,
)
from services.integration.token_manager import TokenRefreshUnavailableError, get_access_token
from services.integration.woocommerce_service import WooCommerceService
from services.pricing.ecommerce_push_service import one_price_refusal
from workers.celery_app import celery_app
from workers.event_loop import run_async
from workers.task_database import get_task_session_maker

logger = get_logger(__name__)


# ==============================================================================
# CONFIGURATION
# ==============================================================================

# Price difference threshold to consider as mismatch (in dollars)
PRICE_MISMATCH_THRESHOLD = Decimal("0.05")

# Maximum store products to ask for per run (None = all of them)
MAX_PRODUCTS_PER_RUN: int | None = None

# The time one price verification has. It asks the stores for one product after the other, so it gets
# to some hundred of them; then it asks for no other, waits LAST_ANSWER_SECONDS at most for the last
# answer, and has ended by itself, with its result, 10 s before Celery's soft time limit would end it.
VERIFICATION_RUN_SECONDS = settings.CELERY_TASK_SOFT_TIME_LIMIT - 30
LAST_ANSWER_SECONDS = 20

# A store is given up for the rest of the run once two or more of its products in a row could not be had
# and that took this long together. With all retries one product takes 7 s (Shopify) or 10 s
# (WooCommerce) if the store answers with an error at once, 30 s if it limits requests (HTTP 429), and
# 47 s or 70 s if it does not answer. One such product alone can be the product's own fault.
MAX_SECONDS_WITHOUT_ANSWER = 20
# A failure that took less is an answer: the product is gone (404), or the store refused the request.
QUICK_FAILURE_SECONDS = 5

# Why _store_token has none, when that may pass. For any other failure the store needs a look, mostly a reconnect.
TOKEN_NOT_REFRESHED = "Store token could not be refreshed yet"

# How old a sync can be before we force a re-check (hours)
STALE_SYNC_HOURS = 24

# Stuck sync recovery config (Bug #6)
STUCK_SYNC_TIMEOUT_MINUTES = 15

# Grace period after a fresh OAuth before the health check is allowed to run.
# Prevents the health check from immediately setting status=ERROR on a
# newly-connected integration before the first sync has had time to complete.
# Once last_sync_at is set (first sync done), the grace period is lifted.
HEALTH_CHECK_GRACE_PERIOD_SECONDS = 10 * 60  # 10 minutes

# Health poll: statuses that should be checked every cycle.
# ACTIVE — verify the token is still valid.
# ERROR  — re-check so we can auto-recover if the merchant reconnected
#          via a different path (e.g., direct OAuth from Partner Dashboard).
# PAUSED / DISCONNECTED are skipped — merchant intentionally offline.
_HEALTH_POLL_STATUSES = {IntegrationStatus.ACTIVE, IntegrationStatus.ERROR}


# ==============================================================================
# ASYNC IMPLEMENTATIONS
# ==============================================================================


async def _verify_all_price_syncs() -> dict:
    """
    Verify prices are in sync between ActualPrice and e-commerce platforms.

    Checks the synced product links of all active stores and reports mismatches.

    FIXED (2026-12-24, BUG-828): the links came in the order of their ids, and what a run found was
    stored once, at its end. With more links than a run has time for, or a store that kept refusing,
    Celery's time limit ended it before that: nothing was stored, and links late in the order were
    never looked at. Now a store product is asked for once for all its variants, and what it costs is
    stored at once, the products come in another order in every run, a store that does not answer is
    given up (MAX_SECONDS_WITHOUT_ANSWER), and a run ends by itself (VERIFICATION_RUN_SECONDS).

    Each mismatch says whether the product's stores share one price ("variants_differ", BUG-556):
    if they do not, the product's one price is not what every link should have. Decided from the
    prices just read; a link whose price could not be read, also one the run did not get to or one
    to a store in ERROR, which is not asked, counts as another price, as it does for a push. Why is
    in "error_code", the one such a push has (one_price_refusal).

    Returns:
        Dict with verification results and any mismatches found
    """
    started = monotonic()
    session_maker = get_task_session_maker()

    results = {
        "checked": 0,
        "matched": 0,
        "mismatched": 0,
        "errors": 0,
        "mismatches": [],
        "error_details": [],
    }
    # What each product's stores answered: {product id: {link id: price, None if unknown}}.
    store_prices: dict[UUID, dict[UUID, Decimal | None]] = defaultdict(dict)

    async with session_maker() as db:
        synced_links = (
            select(ProductIntegrationLink, Product, Integration)
            .join(Product, Product.id == ProductIntegrationLink.product_id)
            .join(Integration, Integration.id == ProductIntegrationLink.integration_id)
            .where(ProductIntegrationLink.sync_enabled)
        )
        ids = synced_links.with_only_columns(
            ProductIntegrationLink.product_id,
            ProductIntegrationLink.id,
            ProductIntegrationLink.integration_id,
            ProductIntegrationLink.external_product_id,
            Integration.status,
        ).where(Integration.status.in_((IntegrationStatus.ACTIVE, IntegrationStatus.ERROR)))
        # The store products to ask for: {product id: {(integration id, external product id): its links}}.
        to_ask: dict[UUID, Counter] = defaultdict(Counter)
        for product_id, link_id, integration_id, external_product_id, status in await db.execute(ids):
            store_prices[product_id][link_id] = None
            if status == IntegrationStatus.ACTIVE:
                to_ask[product_id][integration_id, external_product_id] += 1
        product_ids = list(to_ask)
        random.shuffle(product_ids)
        questions = [
            (product_id, *store_product, links)
            for product_id in product_ids
            for store_product, links in to_ask[product_id].items()
        ][:MAX_PRODUCTS_PER_RUN]
        links_to_check = links_left = sum(links for *_, links in questions)

        logger.info(f"Checking {links_to_check} product-integration links")

        services = {"woocommerce": WooCommerceService(), "shopify": ShopifyService()}
        unavailable: dict[UUID, str] = {}  # the stores that are not asked (again) in this run, and why
        failed_for: dict[UUID, list[float]] = defaultdict(list)  # see _ask_for_product

        for product_id, integration_id, external_product_id, links in questions:
            time_left = VERIFICATION_RUN_SECONDS - (monotonic() - started)
            if time_left < 0:
                logger.warning(
                    f"Sync verification ran out of time: {links_left} of {links_to_check} "
                    f"product-integration links not checked in this run"
                )
                break
            links_left -= links

            # Read now: since the run began the product may have been unlinked or its price changed, and
            # its store paused, disconnected or found in ERROR.
            stmt = synced_links.where(
                ProductIntegrationLink.product_id == product_id,
                ProductIntegrationLink.integration_id == integration_id,
                ProductIntegrationLink.external_product_id == external_product_id,
                Integration.status == IntegrationStatus.ACTIVE,
            )
            rows = (await db.execute(stmt.execution_options(populate_existing=True))).all()
            if not rows:
                continue
            _, product, integration = rows[0]
            named = {"product_id": str(product.id), "product_name": product.name}  # a rollback expires the rows
            our_price = Decimal(str(product.current_price)) if product.current_price else Decimal("0")

            results["checked"] += len(rows)
            unsettled = len(rows)  # the links that have no result yet

            try:
                external_product = await _ask_for_product(
                    db,
                    services,
                    integration,
                    external_product_id,
                    unavailable,
                    failed_for,
                    seconds=time_left + LAST_ANSWER_SECONDS,
                )

                for link, _, _ in rows:
                    platform_price = _resolve_link_price(external_product, link)

                    if platform_price is None:
                        unsettled -= 1
                        results["errors"] += 1
                        error = unavailable.get(integration.id, "Could not fetch price from platform")
                        results["error_details"].append({**named, "error": error})
                        continue

                    their_price = Decimal(str(platform_price))
                    price_diff = abs(our_price - their_price)
                    store_prices[product_id][link.id] = their_price

                    if price_diff <= PRICE_MISMATCH_THRESHOLD:
                        # The price just read from the platform, and when: the fields the sync
                        # code keeps for that (link_repo.update_prices). FIXED (2026-11-30): this
                        # wrote link.last_sync_verified_at, which ProductIntegrationLink does not
                        # have (no migration creates that column), so SQLModel raised ValueError
                        # and every matching price was counted as matched and as an error.
                        # Not over a link that a push or a sync has written since it was read, before
                        # the store was asked: their price is the newer one.
                        await db.execute(
                            update(ProductIntegrationLink)
                            .where(ProductIntegrationLink.id == link.id)
                            .where(ProductIntegrationLink.updated_at == link.updated_at)
                            .values(external_price=float(their_price), last_price_pull_at=datetime.now(UTC))
                            .execution_options(synchronize_session=False)
                        )
                    else:
                        unsettled -= 1
                        results["mismatched"] += 1
                        mismatch_info = {
                            **named,
                            "our_price": float(our_price),
                            "platform_price": float(their_price),
                            "difference": float(price_diff),
                            "platform": integration.platform,
                            "store_url": integration.store_url,
                            "external_product_id": link.external_product_id,
                            "last_push_at": link.last_price_push_at.isoformat() if link.last_price_push_at else None,
                            # The link whose price this is: _auto_fix_price_mismatches pushes through it.
                            "link_id": str(link.id),
                            "integration_id": str(integration.id),
                        }
                        results["mismatches"].append(mismatch_info)
                        logger.warning(
                            f"Price mismatch detected: {product.name} - "
                            f"ActualPrice: ${our_price}, {integration.platform}: ${their_price} "
                            f"(diff: ${price_diff})"
                        )

                if unsettled:  # the links whose price matches
                    await db.commit()
                    results["matched"] += unsettled

            except SoftTimeLimitExceeded:
                raise  # the task's time is up (BUG-819): an Exception, but not this product's error
            except Exception as e:
                await db.rollback()
                results["errors"] += unsettled
                results["error_details"].extend({**named, "error": type(e).__name__} for _ in range(unsettled))
                logger.error(f"Error checking product {named['product_id']}: {type(e).__name__}")

    for mismatch in results["mismatches"]:
        error_code = one_price_refusal(store_prices[UUID(mismatch["product_id"])].values())
        mismatch["variants_differ"] = error_code is not None
        if error_code:
            mismatch["error_code"] = error_code

    logger.info(
        f"Sync verification complete: "
        f"{results['checked']} checked, {results['matched']} matched, "
        f"{results['mismatched']} mismatched, {results['errors']} errors"
    )

    return results


async def _ask_for_product(
    db: AsyncSession,
    services: dict,
    integration: Integration,
    external_product_id: str,
    unavailable: dict[UUID, str],
    failed_for: dict[UUID, list[float]],
    *,
    seconds: float,
) -> ExternalProduct | None:
    """
    The product as its store has it now, or None: also when the answer takes longer than `seconds`.

    `failed_for` keeps how long each product took that could not be had, by store and since the store's
    last answer. A store that does not answer (MAX_SECONDS_WITHOUT_ANSWER) goes into `unavailable`, as
    one does whose token could not be had (_store_token): each of its products would take as long.
    """
    access_token = await _store_token(db, integration, unavailable)
    service = services.get(integration.platform.lower())
    if access_token is None or service is None:
        return None
    asked_at = monotonic()
    product = None
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(seconds):
            product = await service.fetch_single_product(
                store_url=integration.store_url, access_token=access_token, external_product_id=external_product_id
            )
    took = monotonic() - asked_at
    failed = failed_for[integration.id]
    if product is not None:
        failed.clear()
    elif took > QUICK_FAILURE_SECONDS:
        failed.append(took)
        if len(failed) > 1 and sum(failed) > MAX_SECONDS_WITHOUT_ANSWER:
            unavailable[integration.id] = "The store did not answer in this run"
    return product


async def _store_token(db: AsyncSession, integration: Integration, failures: dict[UUID, str]) -> str | None:
    """
    The store's token, or None, with the reason in `failures`.

    A store in `failures` is not asked for again: an expired Shopify token would otherwise be sent
    to Shopify for a refresh, under the shop's lock, for every one of its links. Credentials that
    cannot be read, or whose renewal the store refused, set the store to ERROR: only a reconnect helps
    (BUG-012).
    """
    if integration.id in failures:
        return None
    try:
        return await get_access_token(db, integration, decrypt=credential_reader(integration, decrypt_token))
    except SoftTimeLimitExceeded:
        raise  # the task's time is up (BUG-819): an Exception, but not the token's
    except TokenRefreshUnavailableError:
        failures[integration.id] = TOKEN_NOT_REFRESHED
    except Exception as e:
        failures[integration.id] = f"Store token could not be had: {type(e).__name__}"
        if isinstance(e, CredentialsInvalidError):
            await record_reconnect_required(db, integration)
            await db.commit()  # the store's row is locked until then
    return None


def _resolve_link_price(external_product: ExternalProduct | None, link: ProductIntegrationLink) -> float | None:
    """
    The price the store's answer gives for what `link` points to, None if it gives none.

    As ProductSyncService._store_prices has it: the product's price is not that of a variant which the
    answer does not name, such as one deleted in the store, or a variation in WooCommerce, whose answer
    has only the ids of a product's variations. Taking it for that (BUG-830) could store the same price
    for variants that differ, and the next push then overwrote theirs. A variant id that is the
    product's own stands for no variant (migration cbc9741ade41).
    """
    if external_product is None:
        return None
    if not link.external_variant_id or link.external_variant_id == link.external_product_id:
        return external_product.price
    variants = external_product.variants or []
    return next((variant.price for variant in variants if str(variant.id) == link.external_variant_id), None)


async def _auto_fix_price_mismatches(dry_run: bool = True) -> dict:
    """
    Automatically fix price mismatches by pushing ActualPrice to platform.

    Each mismatch is pushed through the link whose price was found to differ: that link's
    integration, external product and variant. FIXED (2026-12-01): it was pushed through
    the product's first sync-enabled link, whichever integration that link belongs to, so
    for a product linked to two stores (or to two variants) the price could be pushed to
    the store that matched and never to the one that did not.

    A product whose stores (or variants) do not share one price is skipped, as an applied price
    is refused (VARIANT_PRICES_DIFFER, or VARIANT_PRICE_UNKNOWN when a price could not be read):
    its one price would overwrite those of the others (BUG-556).
    A store whose token cannot be had is asked for nothing; each of its products counts as failed and
    has a detail with the reason (TOKEN_REFRESH_UNAVAILABLE or CREDENTIALS_INVALID).

    Args:
        dry_run: If True, only report what would be fixed without making changes

    Returns:
        Dict with fix results
    """
    session_maker = get_task_session_maker()

    results = {
        "dry_run": dry_run,
        "found": 0,
        "fixed": 0,
        "failed": 0,
        "skipped": 0,
        "details": [],
    }

    verification = await _verify_all_price_syncs()
    mismatches = verification.get("mismatches", [])
    results["found"] = len(mismatches)

    if dry_run or not mismatches:
        results["details"] = mismatches
        return results

    async with session_maker() as db:
        woo_service = WooCommerceService()
        shopify_service = ShopifyService()
        token_failures: dict[UUID, str] = {}

        for mismatch in mismatches:
            if mismatch.get("variants_differ"):
                results["skipped"] += 1
                results["details"].append(mismatch)  # with its error_code
                continue

            product_id = UUID(mismatch["product_id"])

            product_stmt = select(Product).where(Product.id == product_id)
            product_result = await db.execute(product_stmt)
            product = product_result.scalars().first()

            if not product:
                results["failed"] += 1
                continue

            link_stmt = (
                select(ProductIntegrationLink)
                .where(ProductIntegrationLink.id == UUID(mismatch["link_id"]))
                .where(ProductIntegrationLink.product_id == product_id)
                .where(ProductIntegrationLink.sync_enabled)
            )
            link_result = await db.execute(link_stmt)
            link = link_result.scalars().first()

            if not link:
                results["failed"] += 1
                continue

            integration_stmt = select(Integration).where(Integration.id == link.integration_id)
            integration_result = await db.execute(integration_stmt)
            integration = integration_result.scalars().first()

            if not integration:
                results["failed"] += 1
                continue

            try:
                access_token = await _store_token(db, integration, token_failures)
                if access_token is None:
                    why = token_failures[integration.id]
                    error_code = "TOKEN_REFRESH_UNAVAILABLE" if why == TOKEN_NOT_REFRESHED else "CREDENTIALS_INVALID"
                    results["failed"] += 1
                    results["details"].append({**mismatch, "error_code": error_code})
                    logger.warning(f"{product.name} not fixed. {why}")
                    continue

                from services.integration.schemas import PriceUpdateRequest

                request = PriceUpdateRequest(
                    external_product_id=link.external_product_id,
                    external_variant_id=link.external_variant_id,
                    new_price=product.current_price,
                )

                if integration.platform.lower() == "woocommerce":
                    response = await woo_service.update_price(
                        store_url=integration.store_url, access_token=access_token, request=request
                    )
                elif integration.platform.lower() == "shopify":
                    response = await shopify_service.update_price(
                        store_url=integration.store_url, access_token=access_token, request=request
                    )
                else:
                    results["failed"] += 1
                    continue

                if response.result.value == "success":
                    link.last_price_push_at = datetime.now(UTC)
                    link.external_price = product.current_price
                    db.add(link)
                    await db.commit()  # now: the time limit may end the run at the next push (BUG-828)
                    results["fixed"] += 1
                    logger.info(
                        f"Auto-fixed price for {product.name}: ${mismatch['platform_price']} -> ${product.current_price}"
                    )
                else:
                    results["failed"] += 1
                    # Not response.error: it can quote the store's answer
                    logger.error(f"Failed to auto-fix {product.name}: {response.result.value}")

            except SoftTimeLimitExceeded:
                raise  # the task's time is up (BUG-819): an Exception, but not this product's error
            except Exception as e:
                await db.rollback()
                results["failed"] += 1
                logger.error(f"Error fixing product {product_id}: {type(e).__name__}")

    return results


async def _get_sync_status_report() -> dict:
    """
    Generate a comprehensive sync status report.

    Returns:
        Dict with sync health metrics
    """
    session_maker = get_task_session_maker()

    async with session_maker() as db:
        total_stmt = select(ProductIntegrationLink).where(ProductIntegrationLink.sync_enabled)
        total_result = await db.execute(total_stmt)
        total_links = list(total_result.scalars().all())

        recent_threshold = datetime.now(UTC) - timedelta(hours=STALE_SYNC_HOURS)
        recent_count = sum(
            1 for link in total_links if link.last_price_push_at and link.last_price_push_at > recent_threshold
        )

        products_stmt = select(Product).where(
            Product.id.in_(select(ProductIntegrationLink.product_id).where(ProductIntegrationLink.sync_enabled))
        )
        products_result = await db.execute(products_stmt)
        products = {p.id: p for p in products_result.scalars().all()}

        mismatch_count = 0
        for link in total_links:
            product = products.get(link.product_id)
            if product and link.external_price:
                our_price = Decimal(str(product.current_price)) if product.current_price else Decimal("0")
                their_price = Decimal(str(link.external_price))
                if abs(our_price - their_price) > PRICE_MISMATCH_THRESHOLD:
                    mismatch_count += 1

        return {
            "total_synced_products": len(total_links),
            "recently_synced": recent_count,
            "stale_syncs": len(total_links) - recent_count,
            "known_mismatches": mismatch_count,
            "sync_health_percent": round((len(total_links) - mismatch_count) / len(total_links) * 100, 1)
            if total_links
            else 100.0,
            "checked_at": datetime.now(UTC).isoformat(),
        }


async def _recover_stuck_syncs() -> dict:
    """
    Recover integrations stuck in 'syncing' status.

    Note (2026-01-28): Added to fix Bug #6 where syncs would get stuck
    in 'syncing' status forever if the worker crashed.
    """
    session_maker = get_task_session_maker()

    results = {
        "checked": 0,
        "recovered": 0,
        "still_running": 0,
        "details": [],
    }

    cutoff = datetime.now(UTC) - timedelta(minutes=STUCK_SYNC_TIMEOUT_MINUTES)

    async with session_maker() as db:
        # Locked until the commit, in the order of the ids: the text depends on what the store says by now
        stmt = (
            select(Integration)
            .where(Integration.sync_status == "syncing")
            .order_by(Integration.id)
            .with_for_update(key_share=True)
        )
        result = await db.execute(stmt)
        integrations = result.scalars().all()

        results["checked"] = len(integrations)

        for integration in integrations:
            log_stmt = (
                select(IntegrationSyncLog)
                .where(IntegrationSyncLog.integration_id == integration.id)
                .where(IntegrationSyncLog.completed_at.is_(None))
                .order_by(IntegrationSyncLog.started_at.desc())
                .limit(1)
            )
            log_result = await db.execute(log_stmt)
            stuck_log = log_result.scalars().first()

            if stuck_log and stuck_log.started_at < cutoff:
                now = datetime.now(UTC)
                stuck_duration_minutes = (now - stuck_log.started_at).total_seconds() / 60

                stuck_log.success = False
                stuck_log.error_details = (
                    f"Sync timed out after {stuck_duration_minutes:.1f} minutes "
                    f"(recovered by cleanup task at {now.isoformat()})"
                )
                stuck_log.completed_at = now
                stuck_log.duration_seconds = (now - stuck_log.started_at).total_seconds()
                db.add(stuck_log)

                integration.sync_status = "error"
                if is_still_synced(integration) and not asks_for_a_reconnect(integration):
                    integration.error_message = "Sync was interrupted. Please try again."
                db.add(integration)

                results["recovered"] += 1
                results["details"].append(
                    {
                        "integration_id": str(integration.id),
                        "store_url": integration.store_url,
                        "stuck_for_minutes": stuck_duration_minutes,
                        "action": "recovered",
                    }
                )

                logger.warning(
                    f"Recovered stuck sync for integration {integration.id} "
                    f"({integration.store_url}) - was syncing for "
                    f"{stuck_duration_minutes:.1f} minutes"
                )

            elif stuck_log:
                results["still_running"] += 1

            else:
                recent_log_stmt = (
                    select(IntegrationSyncLog)
                    .where(IntegrationSyncLog.integration_id == integration.id)
                    .order_by(IntegrationSyncLog.started_at.desc())
                    .limit(1)
                )
                recent_result = await db.execute(recent_log_stmt)
                recent_log = recent_result.scalars().first()

                if not recent_log or (recent_log.completed_at is not None):
                    integration.sync_status = "error"
                    if is_still_synced(integration) and not asks_for_a_reconnect(integration):
                        integration.error_message = "Sync status was inconsistent. Please try again."
                    db.add(integration)

                    results["recovered"] += 1
                    results["details"].append(
                        {
                            "integration_id": str(integration.id),
                            "store_url": integration.store_url,
                            "stuck_for_minutes": None,
                            "action": "fixed_inconsistent_state",
                        }
                    )

                    logger.warning(
                        f"Fixed inconsistent sync status for integration {integration.id} ({integration.store_url})"
                    )

        if results["recovered"] > 0:
            await db.commit()

    logger.info(
        f"Stuck sync recovery complete: "
        f"{results['checked']} checked, {results['recovered']} recovered, "
        f"{results['still_running']} still running"
    )

    return results


# ==============================================================================
# ADDED (2026-03-13): Integration health polling
# ==============================================================================


async def _note_missing_currency(
    session_maker: async_sessionmaker[AsyncSession],
    integration: Integration,
    ask: Callable[[str, str], Awaitable[object]],
    access_token: str,
) -> None:
    """
    Note the currency of a store that has none noted: what it answers to `ask` (BUG-1174, 2027-01-02).

    Until then only a product sync noted it, and prices in euros were compared with those of a store that nobody
    had synced since 2026-12-23. In a session of its own: an error here leaves what the caller has loaded as it is.
    """
    if store_currency(integration.settings):
        return
    try:
        code = currency_code(await ask(integration.store_url, access_token))
        if code:
            async with session_maker() as db:
                await note_store_currency(db, integration.id, code)
                await db.commit()
    except SoftTimeLimitExceeded:
        raise  # the task's time is up
    except Exception as exc:  # asked again with the next poll
        logger.info("Health poll: integration %s did not say its currency (%s)", integration.id, type(exc).__name__)


async def _check_all_integration_health() -> dict:
    """
    Poll health of every ACTIVE and ERROR integration and persist results to DB.

    Why both statuses:
    - ACTIVE  → detect newly revoked tokens before a price push fails
    - ERROR   → auto-recover if the merchant reconnected via a different path

    Each integration gets one GraphQL `{ shop { name } }` call, and a healthy one that has no
    currency noted one more, for that (BUG-1174).
    On failure the integration status is set to ERROR with a descriptive
    error_message. On success it is set back to ACTIVE and error_message
    is cleared, unless it is a failed sync's (BUG-952).

    FIXED 2026-12-23 (BUG-809): each result is written as soon as it is there, and only
    to a store that is still ACTIVE or in ERROR with the token that was checked
    (connection_health.py). They were kept for one commit at the end: a store paused or
    disconnected meanwhile was ACTIVE or in ERROR again, and a deleted one made the
    commit fail, which lost the results of every store.

    A check that learns nothing about the connection changes nothing: the store limits
    requests, its token could not be refreshed just now, or an error of ours (FIXED
    2026-12-23, BUG-826 and BUG-827: the first and the last set ERROR, and the store got no
    prices until the next poll).

    This is the background complement to the fix in operations.py:
    - operations.py  → writes status on manual health check
    - this task      → writes status automatically every 30 minutes

    Returns:
        Dict with counts: checked, healthy, unhealthy, errors, recovered
    """
    session_maker = get_task_session_maker()

    results: dict = {
        "checked": 0,
        "healthy": 0,
        "unhealthy": 0,
        "recovered": 0,  # ERROR → ACTIVE transitions
        "errors": 0,  # stores that could not be checked
        "details": [],
    }

    async with session_maker() as db:
        stmt = select(Integration).where(
            Integration.status.in_(_HEALTH_POLL_STATUSES),
            # FIXED 2026-12-21 (BUG-811): an integration whose token the token migration took
            # out of use (b"revoked" with ERROR) has no token to check. Polled, its placeholder
            # was taken for an unreadable token every 30 minutes.
            ~and_(Integration.status == IntegrationStatus.ERROR, Integration.access_token_encrypted == b"revoked"),
        )
        result = await db.execute(stmt)
        integrations = result.scalars().all()

        if not integrations:
            logger.info("Health poll: no ACTIVE or ERROR integrations to check")
            return results

        logger.info(f"Health poll: checking {len(integrations)} integrations")

        shopify_service = ShopifyService()
        woo_service = WooCommerceService()
        now = datetime.now(UTC)

        for integration in integrations:
            results["checked"] += 1
            previous_status = integration.status

            # ── Grace period ───────────────────────────────────────────────
            # Skip freshly connected integrations that haven't completed their
            # first sync yet. Running a decrypt-based health check immediately
            # after OAuth can fail due to token encoding transitions and sets
            # status=ERROR, triggering a DISCONNECTED→ACTIVE→ERROR loop.
            # Once last_sync_at is populated the grace period is lifted.
            if integration.last_sync_at is None:
                age_seconds = (now - integration.updated_at).total_seconds()
                if age_seconds < HEALTH_CHECK_GRACE_PERIOD_SECONDS:
                    logger.info(
                        f"Health poll: skipping {integration.id} "
                        f"({integration.store_url}) — no first sync yet, "
                        f"within {HEALTH_CHECK_GRACE_PERIOD_SECONDS // 60}min grace period"
                    )
                    results["healthy"] += 1
                    continue

            # ── Decrypt ────────────────────────────────────────────────────
            try:
                access_token = await get_access_token(db, integration, decrypt=decrypt_token)
            except TokenRefreshUnavailableError:
                # FIXED (2026-12-15): the Shopify token expired and could not be refreshed
                # just now (no answer, 429, 5xx, the app's credentials refused). Transient:
                # the refresh token is kept and the next poll tries again, so the status
                # stays as it is. Until then this was "Stored credentials are invalid".
                logger.warning(
                    "Health poll: integration %s: the Shopify token could not be refreshed yet; status unchanged",
                    integration.id,
                )
                results["errors"] += 1
                results["details"].append(
                    {
                        "integration_id": str(integration.id),
                        "store_url": integration.store_url,
                        "platform": integration.platform.value,
                        "result": "refresh_unavailable",
                    }
                )
                continue
            except SoftTimeLimitExceeded:
                # FIXED 2026-12-21 (BUG-819): the task's time is up. An Exception, so it was
                # taken for an unusable token: ERROR, "Stored credentials are invalid".
                raise
            except CredentialsInvalidError as exc:
                # FIXED 2026-12-23 (BUG-809): the store was deleted, or Shopify refused to
                # refresh its token, which token_manager has recorded: nothing to write. It was
                # taken for an unreadable token, as below.
                logger.warning(f"Health poll: integration {integration.id} not checked: {exc.detail}")
                results["errors"] += 1
                results["details"].append(
                    {
                        "integration_id": str(integration.id),
                        "store_url": integration.store_url,
                        "platform": integration.platform.value,
                        "result": "credentials_invalid",
                    }
                )
                continue
            except ValueError as exc:  # decrypt_token's: the stored token or keys cannot be read
                logger.warning(
                    f"Health poll: failed to decrypt token for "
                    f"integration {integration.id} ({integration.store_url}): {exc}"
                )
                await record_unreadable_credentials(db, integration)
                results["errors"] += 1
                results["details"].append(
                    {
                        "integration_id": str(integration.id),
                        "store_url": integration.store_url,
                        "platform": integration.platform.value,
                        "result": "decrypt_failed",
                    }
                )
                continue
            except Exception as exc:
                # FIXED 2026-12-23 (BUG-827): an error of ours, for example no database connection
                # for the refresh. It was taken for an unreadable token too. The type only: the
                # text can hold a statement's values.
                logger.error(f"Health poll: integration {integration.id} not checked: {type(exc).__name__}")
                results["errors"] += 1
                results["details"].append(
                    {
                        "integration_id": str(integration.id),
                        "store_url": integration.store_url,
                        "platform": integration.platform.value,
                        "result": "exception",
                        "error": type(exc).__name__,
                    }
                )
                continue

            # ── Health check ───────────────────────────────────────────────
            try:
                if integration.platform == "shopify":
                    connection_status = await shopify_service.health_check(
                        store_url=integration.store_url,
                        access_token=access_token,
                    )
                else:
                    connection_status = await woo_service.health_check(
                        store_url=integration.store_url,
                        access_token=access_token,
                    )
            except SoftTimeLimitExceeded:
                raise  # the task's time is up (BUG-819): an Exception, but not this store's error
            except Exception as exc:
                logger.error(f"Health poll: unexpected error for integration {integration.id}: {type(exc).__name__}")
                results["errors"] += 1
                results["details"].append(
                    {
                        "integration_id": str(integration.id),
                        "store_url": integration.store_url,
                        "platform": integration.platform.value,
                        "result": "exception",
                        "error": type(exc).__name__,  # its text can hold a statement's values (BUG-711)
                    }
                )
                continue

            # ── Persist result ─────────────────────────────────────────────
            new_status = await record_connection_status(db, integration, connection_status)
            if new_status is None:
                if connection_status == ConnectionStatus.RATE_LIMITED:
                    logger.warning(f"Health poll: integration {integration.id}: the store limits requests; not checked")
                    results["errors"] += 1
                    not_written = "rate_limited"
                else:
                    logger.info(
                        f"Health poll: integration {integration.id} was changed or deleted while it was checked: "
                        f"result ({connection_status.value}) not written"
                    )
                    not_written = "changed_meanwhile"
                results["details"].append(
                    {
                        "integration_id": str(integration.id),
                        "store_url": integration.store_url,
                        "platform": integration.platform.value,
                        "result": not_written,
                    }
                )
                continue

            if new_status == IntegrationStatus.ACTIVE:
                if previous_status == IntegrationStatus.ERROR:
                    # Token was revoked but is now valid again
                    # (e.g., merchant reconnected via Partner Dashboard)
                    results["recovered"] += 1
                    logger.info(
                        f"Health poll: integration {integration.id} ({integration.store_url}) auto-recovered → ACTIVE"
                    )
                else:
                    results["healthy"] += 1

            else:
                results["unhealthy"] += 1

                if previous_status == IntegrationStatus.ACTIVE:
                    logger.warning(
                        f"Health poll: integration {integration.id} "
                        f"({integration.store_url}) went ACTIVE → ERROR: "
                        f"{connection_status.value}"
                    )

            results["details"].append(
                {
                    "integration_id": str(integration.id),
                    "store_url": integration.store_url,
                    "platform": integration.platform.value,
                    "previous_status": previous_status.value,
                    "new_status": new_status.value,
                    "connection_status": connection_status.value,
                }
            )
            if new_status == IntegrationStatus.ACTIVE:
                shopify = integration.platform == EcommercePlatform.SHOPIFY
                ask = shopify_service.shop_currency if shopify else woo_service.fetch_currency
                await _note_missing_currency(session_maker, integration, ask, access_token)

    logger.info(
        f"Health poll complete: {results['checked']} checked, "
        f"{results['healthy']} healthy, {results['unhealthy']} unhealthy, "
        f"{results['recovered']} recovered, {results['errors']} errors"
    )

    return results


# ==============================================================================
# CELERY TASKS
# ==============================================================================


@celery_app.task(name="workers.tasks.sync_verification_tasks.verify_price_syncs")
def verify_price_syncs():
    """
    Verify all product prices are in sync with e-commerce platforms.

    Scheduled: Runs every 6 hours
    """
    return run_async(_verify_all_price_syncs())


@celery_app.task(name="workers.tasks.sync_verification_tasks.auto_fix_mismatches")
def auto_fix_mismatches(dry_run: bool = True):
    """
    Automatically fix price mismatches by pushing ActualPrice to platform.

    Use: Manual trigger, set dry_run=False to actually fix
    """
    return run_async(_auto_fix_price_mismatches(dry_run=dry_run))


@celery_app.task(name="workers.tasks.sync_verification_tasks.get_sync_status")
def get_sync_status():
    """
    Get current sync health status.

    Use: Manual trigger or dashboard polling
    """
    return run_async(_get_sync_status_report())


@celery_app.task(name="workers.tasks.sync_verification_tasks.recover_stuck_syncs")
def recover_stuck_syncs():
    """
    Recover integrations stuck in 'syncing' status.

    Scheduled: Runs every 5 minutes via Celery Beat

    Note (2026-01-28): Added to fix Bug #6 - never-ending sync spinner.
    """
    return run_async(_recover_stuck_syncs())


# ADDED (2026-03-13)
@celery_app.task(name="workers.tasks.sync_verification_tasks.check_all_integration_health")
def check_all_integration_health():
    """
    Poll health of every ACTIVE and ERROR integration and write status to DB.

    Scheduled: Every 30 minutes via Celery Beat.

    Wire into celery_app.py beat_schedule:
        "check-integration-health": {
            "task": "workers.tasks.sync_verification_tasks.check_all_integration_health",
            "schedule": crontab(minute="*/30"),
        },

    What this does:
    - Calls health_check() on each integration (one GraphQL ping per store)
    - Writes ACTIVE or ERROR + error_message back to the integrations table
    - Logs ACTIVE→ERROR transitions as warnings for Sentry pickup
    - Logs ERROR→ACTIVE transitions as auto-recoveries

    This ensures the frontend diagnostic panel always reflects the real
    connection state without waiting for a merchant to manually trigger
    a health check.
    """
    return run_async(_check_all_integration_health())


# ==============================================================================
# EXPIRING SHOPIFY TOKENS (ADDED 2026-12-14)
# ==============================================================================

# Integrations migrated per run, to stay well inside the task time limit (each one is a
# single token request under the shop's lock). The hourly run picks up the rest.
MAX_TOKEN_MIGRATIONS_PER_RUN = 200

# A run stops early (FIXED 2026-12-15) after this many migrations Shopify refused for a
# reason that is not the token, or could not send (the app's client id or secret: every
# other one would be refused the same way) ...
MAX_REFUSED_TOKEN_MIGRATIONS = 3
# ... or after this many failures in a row (Shopify, or the way to it, is down; or every
# answer is unreadable, and each such exchange may have invalidated a token). Any other
# outcome ends the row, "declined" too (FIXED 2026-12-16): a shop that answered 402, 404 or
# 423 shows Shopify was reached, and counting it let a few frozen or closed shops at the
# head of the id order stop every run before the rest.
MAX_FAILED_TOKEN_MIGRATIONS_IN_A_ROW = 10

# After these outcomes the next attempt will most likely end the same way, so for a day the
# integration comes after the others (BUG-808). Not "failed": Shopify may have processed that
# exchange, and only the same integration can still get its pair.
SET_ASIDE_AFTER = frozenset({"dead", "refused", "declined", "undecryptable", "contested", "superseded", "skipped"})
SET_ASIDE_SECONDS = 24 * 3600
# How long a run waits for Redis, all its answers together. After that it goes on without it.
SET_ASIDE_REDIS_SECONDS = 5


class _SetAside:
    """
    The integrations that earlier runs set aside, kept in Redis. A run that Redis does not answer, or
    that has waited SET_ASIDE_REDIS_SECONDS for it, asks no more: it knows and keeps no others.
    """

    def __init__(self) -> None:
        self._client: redis.Redis | None = None
        self._seconds_left: float = SET_ASIDE_REDIS_SECONDS
        self._marked: set[UUID] = set()

    def among(self, integration_ids: list[UUID]) -> set[UUID]:
        marks = integration_ids and self._ask("mget", [self._key(each) for each in integration_ids])
        self._marked = {each for each, mark in zip(integration_ids, marks or [], strict=False) if mark}
        return self._marked

    def exchange_begins(self, integration_id: UUID) -> None:
        """No mark from here on: an exchange that is lost has to be sent again first thing in the next run."""
        if integration_id in self._marked:
            self._ask("delete", self._key(integration_id))

    def add(self, integration_id: UUID, outcome: str) -> None:
        if outcome in SET_ASIDE_AFTER:
            self._ask("set", self._key(integration_id), outcome, ex=SET_ASIDE_SECONDS)

    def close(self) -> None:
        if self._client is not None:
            self._client.close()

    @staticmethod
    def _key(integration_id: UUID) -> str:
        return f"shopify:token_migration:set_aside:{integration_id}"

    def _ask(self, command: str, *args, **kwargs):
        if self._seconds_left <= 0:
            return None
        began = monotonic()
        try:
            if self._client is None:
                self._client = redis.Redis.from_url(
                    settings.REDIS_URL, socket_connect_timeout=2, socket_timeout=2, decode_responses=True
                )
            return getattr(self._client, command)(*args, **kwargs)
        except (redis.RedisError, OSError, ValueError) as exc:  # ValueError: a REDIS_URL redis-py cannot read
            logger.warning("Shopify token migration: Redis did not answer (%s)", type(exc).__name__)
            self._seconds_left = 0
            return None
        finally:
            self._seconds_left -= monotonic() - began


async def _migrate_shopify_tokens_to_expiring() -> dict:
    """
    Swap every stored non-expiring Shopify offline token for an expiring pair.

    Candidates are ACTIVE, PAUSED or ERROR Shopify integrations holding a token (not a
    placeholder: pending, revoked) without a refresh token, in id order. (FIXED
    2026-12-15: until then the first 200 rows without a refresh token, in no order,
    placeholders among them, were picked every hour and could keep the rest from ever
    being reached.)
    ERROR too (FIXED 2026-12-16): Shopify invalidates the old token as soon as it has
    processed an exchange. When its answer is lost (a timeout or a 5xx after Shopify
    processed it, or the run stopped before its commit), the row keeps the old token, the
    health poll then finds that token refused and sets ERROR, and only the same exchange
    sent again within seven days gets the pair back (Shopify answers it with the same
    pair). Leaving ERROR out, as on 2026-12-15, made those merchants reconnect. The cost:
    an ERROR integration whose token Shopify no longer takes is sent once an hour, and
    answered "dead", until its merchant reconnects or disconnects it.
    Id order: an integration that failed is tried again first, at its place, so when
    every exchange fails the same way (an answer that cannot be read) each run stops on
    the same ones instead of moving on to the next merchants. Those that ended in one of
    SET_ASIDE_AFTER in the last day come after all others: 200 of them at the head of the
    order kept the rest from ever being reached (BUG-808). Two effects: failures that such
    integrations used to separate now follow each other, and a run that stops on them leaves
    those set aside for later, for a day at most. And when the day of some that were
    "refused" is over, such a run stops on them instead, at most
    MAX_FAILED_TOKEN_MIGRATIONS_IN_A_ROW more.
    Not DISCONNECTED: nobody uses its token. Not an install nobody has claimed (FIXED
    2026-12-21, BUG-811: such rows were candidates, and the exchange of their old token
    retired the pair of the merchant's own integration): the integration that claims it
    is migrated instead. token_manager decides under the shop's lock whether each still
    needs it, and leaves a shop that another account's integration links alone
    ("contested", "superseded": see migrate_integration_token). One session, and one commit, per integration: a failure
    leaves the others alone, and an integration that failed is tried again next run. The
    run stops early when the app's own credentials are refused
    (MAX_REFUSED_TOKEN_MIGRATIONS) or Shopify cannot be reached
    (MAX_FAILED_TOKEN_MIGRATIONS_IN_A_ROW); what was left is logged.
    """
    from services.integration.shopify_auth import NO_TOKEN_VALUES
    from services.integration.token_manager import migrate_integration_token

    session_maker = get_task_session_maker()
    async with session_maker() as db:
        rows = await db.execute(
            select(Integration.id)
            .where(Integration.platform == EcommercePlatform.SHOPIFY)
            .where(Integration.user_id.is_not(None))
            .where(Integration.refresh_token_encrypted.is_(None))
            .where(Integration.access_token_encrypted.not_in(list(NO_TOKEN_VALUES)))
            .where(
                Integration.status.in_([IntegrationStatus.ACTIVE, IntegrationStatus.PAUSED, IntegrationStatus.ERROR])
            )
            .order_by(Integration.id)
        )
        integration_ids = list(rows.scalars().all())
    set_aside = _SetAside()
    integration_ids.sort(key=set_aside.among(integration_ids).__contains__)  # stable: id order in both halves
    if len(integration_ids) > MAX_TOKEN_MIGRATIONS_PER_RUN:
        integration_ids = integration_ids[:MAX_TOKEN_MIGRATIONS_PER_RUN]
        logger.info(
            "Shopify token migration: more than %s candidates; the rest wait for the next run",
            MAX_TOKEN_MIGRATIONS_PER_RUN,
        )

    counts: dict[str, int] = {}
    stopped = None
    failed_in_a_row = 0
    for position, integration_id in enumerate(integration_ids):
        set_aside.exchange_begins(integration_id)
        try:
            async with session_maker() as db:
                result = await migrate_integration_token(db, integration_id)
            outcome = result.outcome
        except (SoftTimeLimitExceeded, asyncio.CancelledError):
            # FIXED 2026-12-21 (BUG-819): the task's time is up. An Exception, so it was counted
            # as one more failure and the run went on until the hard limit killed it.
            # FIXED 2026-12-23: run_async makes a cancellation of it (workers/event_loop.py), for
            # which nothing was logged.
            logger.warning(
                "Shopify token migration stopped at the task's time limit: %s; %s candidates left for the next run",
                counts,
                len(integration_ids) - position,
            )
            raise
        except Exception as exc:
            logger.error("Token migration of integration %s failed: %s", integration_id, type(exc).__name__)
            outcome = "failed"
        counts[outcome] = counts.get(outcome, 0) + 1
        set_aside.add(integration_id, outcome)
        failed_in_a_row = failed_in_a_row + 1 if outcome == "failed" else 0

        left = len(integration_ids) - position - 1
        if counts.get("refused", 0) >= MAX_REFUSED_TOKEN_MIGRATIONS:
            stopped = "refused"
            logger.error(
                "Shopify token migration stopped: Shopify refused %s requests for a reason that is not the "
                "token, or they could not be sent. Check SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET. "
                "%s candidates left for the next run",
                counts["refused"],
                left,
            )
            break
        if failed_in_a_row >= MAX_FAILED_TOKEN_MIGRATIONS_IN_A_ROW:
            stopped = "failed"
            logger.error(
                "Shopify token migration stopped after %s failures in a row; %s candidates left for the next run",
                failed_in_a_row,
                left,
            )
            break

    set_aside.close()
    if counts:
        logger.info("Shopify token migration run: %s", counts)
    summary: dict = {"candidates": len(integration_ids), **counts}
    if stopped:
        summary["stopped"] = stopped
    return summary


@celery_app.task(name="workers.tasks.sync_verification_tasks.migrate_shopify_tokens_to_expiring")
def migrate_shopify_tokens_to_expiring():
    """
    Migrate stored non-expiring Shopify tokens to expiring ones (hourly, Celery Beat).

    Shopify delists public apps still on non-expiring offline tokens from 2027-01-01.
    New installs already get expiring tokens (exchange_oauth_code asks for them); this
    moves the installs made before that. Safe to run any number of times.
    """
    return run_async(_migrate_shopify_tokens_to_expiring())
