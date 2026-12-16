"""
Outcome Measurement Tasks - Celery tasks for multi-window impact tracking.

These tasks run on a schedule to measure pricing recommendation outcomes
at 7-day, 14-day, and 30-day windows after price application.

This is the engine that makes the feedback loop compound. Without these
tasks running, the multi-window columns stay null, the confidence
calibration has no data, and the intelligence environment doesn't learn.

Schedule:
- measure_outcomes_7d:  Runs daily at 2 AM
- measure_outcomes_14d: Runs daily at 3 AM
- measure_outcomes_30d: Runs daily at 4 AM

Each task:
1. Finds outcomes due for that measurement window
2. Fetches the baseline if the outcome has none: the product's sales in the 7 days
   before the price change (fixed 2026-12-11)
3. Fetches sales data for the window from the merchant's Shopify store
4. Records the revenue/units for the window in one commit with, for the 7-day window,
   the outcome's outcome_score/outcome_label (OutcomeService.label_window, fixed
   2026-12-11; see _labels_outcome for when a window labels)
5. Advances the measurement status state machine

An outcome whose measurement raises is rolled back and left for the next run.

IMPORTANT: Each task creates its own database session to avoid event loop
conflicts when running in Celery's forked worker processes.

Place at: backend/workers/tasks/outcome_measurement_tasks.py
Then register the beat schedule in celery_app.py
"""

# ==============================================================================
# IMPORTS
# ==============================================================================

import re
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from sqlmodel import select

from core.config import settings
from core.encryption import decrypt_token
from core.logging import get_logger
from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.recommendation_outcome import OutcomeLabel, RecommendationOutcome
from services.integration.shopify_service import ShopifyService
from services.integration.token_manager import get_access_token
from services.pricing.outcome_measurement import OutcomeMeasurementService
from services.pricing.outcome_service import OutcomeService
from workers.celery_app import celery_app
from workers.event_loop import run_async

logger = get_logger(__name__)

WINDOW_DAYS = {"7d": 7, "14d": 14, "30d": 30}

# Outcomes asked for per batch.
BATCH_SIZE = 50

# The baseline a window is compared with: the product's sales in the days before the price change.
BASELINE_DAYS = 7

# How far back a store's orders can be read: the app has the read_orders scope, which reaches
# the last 60 days (all orders need read_all_orders). An older baseline is not asked for: the
# store would answer "no sales". A window that starts earlier does not label the outcome.
ORDER_HISTORY_DAYS = 60

# The window that labels an outcome: the same length as the baseline, so both requests have the
# same exposure to the store's sales fetch, which stops at 1,000 orders of the whole store
# (ShopifyOrdersMixin.fetch_product_sales_data) without saying so. The 14- and 30-day windows
# would come back short against a complete 7-day baseline for a store above about 71 or 33
# orders a day, and read as a fall in sales; they record their revenue, units and lift only.
LABEL_WINDOW = "7d"


# ==============================================================================
# HELPERS (same pattern as pricing_tasks.py)
# ==============================================================================


def get_task_session_maker():
    """
    Create a fresh async session maker for Celery tasks.

    Uses NullPool to prevent connection reuse across forked processes.
    """
    db_url = settings.DATABASE_URL

    if db_url.startswith("postgresql://"):
        db_url = db_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    if "sslmode=" in db_url:
        db_url = re.sub(r"[\?&]sslmode=[^&]*", "", db_url)
        db_url = db_url.replace("?&", "?").replace("&&", "&").rstrip("?&")

    use_ssl = "neon.tech" in db_url or "railway" in db_url

    engine = create_async_engine(
        db_url,
        echo=False,
        poolclass=NullPool,
        connect_args={"ssl": True} if use_ssl else {},
    )

    return sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )


# ==============================================================================
# ASYNC IMPLEMENTATIONS
# ==============================================================================


async def _measure_outcomes(window: str):
    """
    Measure outcomes for a specific time window.

    Flow:
    1. Get outcomes due for this window (batches of 50 not yet tried in this run)
    2. For each outcome: fetch its baseline if it has none, then the window's sales
       from the merchant's platform
    3. Record the measurement, with the label if this window labels it (one commit)
    4. Repeat until no more outcomes are due

    An outcome that raises is rolled back and not tried again in this run (before
    2026-12-11 the next batch returned it again, and the loop fetched it until the task's
    time limit); it is still due, so the next run retries it.
    """
    session_maker = get_task_session_maker()
    total_measured = 0
    total_failed = 0
    total_skipped = 0
    tried: set = set()
    # Tried and rolled back: still due, so a later batch can return them again. (A measured or
    # failed outcome is no longer due: it does not come back and does not widen the batch.)
    still_due: set = set()

    async with session_maker() as db:
        measurement_service = OutcomeMeasurementService(db)
        outcome_service = OutcomeService(db)

        while True:
            # Next batch: up to BATCH_SIZE outcomes not tried yet. The due outcomes come oldest
            # first and those still due from this run can be among them, so ask for that many more.
            due = await measurement_service.get_outcomes_due_for_measurement(
                window=window,
                batch_size=BATCH_SIZE + len(still_due),
            )
            outcome_ids = [outcome.id for outcome in due if outcome.id not in tried]

            if not outcome_ids:
                break

            logger.info(f"[{window}] Processing batch of {len(outcome_ids)} outcomes")

            for outcome_id in outcome_ids:
                tried.add(outcome_id)
                try:
                    # From the identity map, or loaded again after a rollback.
                    outcome = await db.get(RecommendationOutcome, outcome_id)

                    if outcome.measurement_window_hours <= 0:
                        baseline = await _fetch_baseline(db, outcome)
                        if baseline is not None:
                            outcome_service.record_baseline(
                                outcome, baseline["revenue"], baseline["units"], hours=BASELINE_DAYS * 24
                            )

                    sales_data = await _fetch_sales_data(
                        db=db,
                        product_id=outcome.product_id,
                        user_id=outcome.user_id,
                        price_applied_at=outcome.price_applied_at,
                        window=window,
                    )

                    if sales_data is None:
                        # Can't fetch data — mark as failed so we don't retry forever
                        await measurement_service.mark_measurement_failed(outcome.id)
                        total_failed += 1
                        logger.warning(
                            f"[{window}] No sales data for product {outcome.product_id}, "
                            f"marking outcome {outcome.id} as failed"
                        )
                        continue

                    # Set on the same instance: record_window_measurement commits it all.
                    if _labels_outcome(outcome, window):
                        outcome_service.label_window(
                            outcome, WINDOW_DAYS[window], sales_data["revenue"], sales_data["units"]
                        )
                    await measurement_service.record_window_measurement(
                        outcome_id=outcome.id,
                        window=window,
                        revenue=sales_data["revenue"],
                        units=sales_data["units"],
                        margin=sales_data.get("margin"),
                    )
                    total_measured += 1

                except Exception as e:
                    await db.rollback()
                    still_due.add(outcome_id)
                    total_failed += 1
                    # The type only: the text of a store or database error can carry what it was sent.
                    logger.error("[%s] Error measuring outcome %s: %s", window, outcome_id, type(e).__name__)
                    # Don't mark as failed on transient errors — retried next run
                    continue

    logger.info(
        f"[{window}] Measurement complete: {total_measured} measured, {total_failed} failed, {total_skipped} skipped"
    )

    return {
        "window": window,
        "measured": total_measured,
        "failed": total_failed,
        "skipped": total_skipped,
    }


async def _fetch_sales_data(
    db: AsyncSession,
    product_id,
    user_id,
    price_applied_at: datetime,
    window: str,
) -> dict | None:
    """
    Fetch sales data for a product over a specific time window.

    Wired to real Shopify GraphQL Orders API via ShopifyService.
    WooCommerce support: add elif branch when WooCommerce orders service exists.

    Flow:
    1. Look up merchant's active integration
    2. Find the ProductIntegrationLink for this product (get external_product_id)
    3. Decrypt access token
    4. Call ShopifyService.fetch_product_sales_data() for the window period
    5. Return {revenue, units} or None if any step fails
    """
    window_days = WINDOW_DAYS.get(window)
    if not window_days:
        return None

    window_start = price_applied_at
    window_end = price_applied_at + timedelta(days=window_days)
    return await _fetch_sales_between(db, product_id, user_id, window_start, window_end, window)


def _labels_outcome(outcome: RecommendationOutcome, window: str, now: datetime | None = None) -> bool:
    """
    Whether measuring `window` sets the outcome's outcome_score/outcome_label.

    An outcome is labelled once: by record_outcome's own 48-hour comparison when that was
    conclusive, otherwise by its 7-day window. So:
    - only LABEL_WINDOW labels; the 14- and 30-day windows keep the label (see LABEL_WINDOW);
    - only an outcome still INCONCLUSIVE (record_merchant_decision writes INCONCLUSIVE);
    - only when the window starts within ORDER_HISTORY_DAYS: the store leaves older orders out
      of its answer, which would read as a fall in sales.
    """
    now = now or datetime.now(UTC)
    return (
        window == LABEL_WINDOW
        and outcome.outcome_label == OutcomeLabel.INCONCLUSIVE
        and outcome.price_applied_at >= now - timedelta(days=ORDER_HISTORY_DAYS)
    )


async def _fetch_baseline(db: AsyncSession, outcome: RecommendationOutcome, now: datetime | None = None) -> dict | None:
    """
    The product's sales in the BASELINE_DAYS before the outcome's price change, or None.

    None when the store does not answer, and without asking when those days start more than
    ORDER_HISTORY_DAYS ago (the store's answer would leave the older orders out).
    """
    now = now or datetime.now(UTC)
    baseline_end = outcome.price_applied_at
    baseline_start = baseline_end - timedelta(days=BASELINE_DAYS)
    if baseline_start < now - timedelta(days=ORDER_HISTORY_DAYS):
        return None
    # The store's range includes both ends: stop a second before the change, which the window counts.
    return await _fetch_sales_between(
        db,
        outcome.product_id,
        outcome.user_id,
        baseline_start,
        baseline_end - timedelta(seconds=1),
        "baseline",
    )


async def _fetch_sales_between(
    db: AsyncSession,
    product_id,
    user_id,
    window_start: datetime,
    window_end: datetime,
    window: str,
) -> dict | None:
    """Steps 1-5 of _fetch_sales_data, for sales from window_start to window_end (`window` names it in the log)."""
    # Step 1: Get active integration for this merchant
    stmt = select(Integration).where(
        Integration.user_id == user_id,
        Integration.status == IntegrationStatus.ACTIVE,
    )
    result = await db.execute(stmt)
    integration = result.scalars().first()

    if not integration:
        logger.debug(f"No active integration for user {user_id}")
        return None

    # Step 2: Find the product link (maps our product_id to Shopify's external_product_id)
    link_stmt = select(ProductIntegrationLink).where(
        ProductIntegrationLink.product_id == product_id,
        ProductIntegrationLink.integration_id == integration.id,
        ProductIntegrationLink.sync_enabled,
    )
    link_result = await db.execute(link_stmt)
    link = link_result.scalars().first()

    if not link:
        logger.debug(f"No product link for product {product_id} in integration {integration.id}")
        return None

    # Step 3: Decrypt access token
    try:
        access_token = await get_access_token(db, integration, decrypt=decrypt_token)
    except Exception as e:
        logger.error(f"Failed to decrypt access token for integration {integration.id}: {e}")
        return None

    # Step 4: Call platform-specific orders API
    if integration.platform == EcommercePlatform.SHOPIFY:
        shopify = ShopifyService()
        sales_data = await shopify.fetch_product_sales_data(
            store_url=integration.store_url,
            access_token=access_token,
            external_product_id=link.external_product_id,
            created_at_min=window_start.isoformat(),
            created_at_max=window_end.isoformat(),
        )

        if sales_data is None:
            logger.warning(
                f"Shopify returned no sales data for product {link.external_product_id} "
                f"({window_start.date()} to {window_end.date()})"
            )
            return None

        logger.info(
            f"[{window}] Shopify sales for product {link.external_product_id}: "
            f"${sales_data['revenue']}, {sales_data['units']} units "
            f"({window_start.date()} to {window_end.date()})"
        )
        return sales_data

    elif integration.platform == EcommercePlatform.WOOCOMMERCE:
        # TODO: Wire WooCommerce orders API when service is ready
        # from services.integration.woocommerce_service import WooCommerceService
        # woo = WooCommerceService()
        # return await woo.fetch_product_sales_data(...)
        logger.debug(f"WooCommerce sales data fetch not yet implemented. Product {product_id}, window {window}")
        return None

    else:
        logger.warning(f"Unsupported platform: {integration.platform}")
        return None


async def _get_measurement_stats():
    """Get counts by measurement status for monitoring."""
    session_maker = get_task_session_maker()

    async with session_maker() as db:
        service = OutcomeMeasurementService(db)
        stats = await service.get_measurement_stats()

        logger.info(f"Measurement pipeline stats: {stats}")
        return stats


# ==============================================================================
# CELERY TASKS
# ==============================================================================


@celery_app.task(name="workers.tasks.outcome_measurement_tasks.measure_outcomes_7d")
def measure_outcomes_7d():
    """
    Measure 7-day impact for applied recommendations.

    Picks up outcomes in 'decision_recorded' or 'single_measured' status
    where price_applied_at is 7+ days ago. Fetches sales data from
    Shopify and records revenue + units.

    Scheduled: Daily at 2 AM
    """
    return run_async(_measure_outcomes("7d"))


@celery_app.task(name="workers.tasks.outcome_measurement_tasks.measure_outcomes_14d")
def measure_outcomes_14d():
    """
    Measure 14-day impact for applied recommendations.

    Picks up outcomes in 'measured_7d' status where price_applied_at
    is 14+ days ago.

    Scheduled: Daily at 3 AM
    """
    return run_async(_measure_outcomes("14d"))


@celery_app.task(name="workers.tasks.outcome_measurement_tasks.measure_outcomes_30d")
def measure_outcomes_30d():
    """
    Measure 30-day impact for applied recommendations.

    Picks up outcomes in 'measured_14d' status where price_applied_at
    is 30+ days ago.

    Scheduled: Daily at 4 AM
    """
    return run_async(_measure_outcomes("30d"))


@celery_app.task(name="workers.tasks.outcome_measurement_tasks.measurement_stats")
def measurement_stats():
    """
    Report measurement pipeline stats.

    Use: Manual trigger or daily monitoring task.
    Shows how many outcomes are in each measurement status.
    """
    return run_async(_get_measurement_stats())
