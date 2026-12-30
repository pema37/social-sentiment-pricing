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
3. Fetches sales data for the window from the merchant's stores that took the price
4. Records the revenue/units for the window in one commit with, for the 7-day window,
   the outcome's outcome_score/outcome_label (OutcomeService.label_window, fixed
   2026-12-11; see _labels_outcome for when a window labels)
5. Advances the measurement status state machine

An outcome whose measurement raises is rolled back and left for the next run.

FIX (2026-12-21, BUG-618): the sales were asked of the merchant's first active store, whichever
it was, so with two stores the products of the other one had "no link" and their outcomes were
marked failed for good; so was every outcome due while a token could not be refreshed, or while
its store was not connected. The store asked is now the one the product is linked to
(_linked_stores), also while its status is ERROR, and those outcomes wait like the others whose
store cannot answer now (MAX_LATE_DAYS), store by store: one store that cannot answer no longer
holds up the merchant's other stores.

FIX (2026-12-21, review E5):
- A run watches its time (RUN_SECONDS): it ended wherever Celery's soft time limit found it. What
  it has no time for stays due.
- A window older than the orders the store returns is not asked for (ORDER_HISTORY_DAYS): the
  short answer was recorded as the window's sales. Its outcome is marked failed.
- An outcome is measured by the sales of every store that took its price, added up
  (_linked_stores), and not at all once one of them no longer has the product. Of two stores one
  was asked, chosen by how they were connected that night: it could be the one whose price had
  not changed, or another than the baseline came from.
- The log has no sales figures.

FIX (2026-12-24):
- BUG-933: the orders of WooCommerce stores are read too; a price only they took was marked failed,
  and one a Shopify store took as well was measured there alone.
- BUG-934: the margin of the baseline, the 7 and the 30 days is recorded (_margin).
- A run asks for each due outcome once (DueCursor). The ones it left due came back in every batch.

IMPORTANT: Each task creates its own database session to avoid event loop
conflicts when running in Celery's forked worker processes.

Place at: backend/workers/tasks/outcome_measurement_tasks.py
Then register the beat schedule in celery_app.py
"""

# ==============================================================================
# IMPORTS
# ==============================================================================

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from time import monotonic
from typing import NamedTuple
from uuid import UUID

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.config import settings
from core.encryption import decrypt_token
from core.logging import get_logger
from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.product import Product
from models.recommendation_outcome import OutcomeLabel, RecommendationOutcome
from services.integration.exceptions import CredentialsInvalidError
from services.integration.shopify_orders import MAX_SALES_FETCH_SECONDS, SalesDataUnavailableError
from services.integration.shopify_service import ShopifyService
from services.integration.store_address import store_address_identity
from services.integration.store_currency import store_currency
from services.integration.stored_credentials import credential_reader, record_reconnect_required
from services.integration.token_manager import get_access_token
from services.integration.woocommerce_service import WooCommerceService
from services.pricing.approval_service import APPLY_CLAIM_LEASE
from services.pricing.outcome_measurement import DueCursor, OutcomeMeasurementService
from services.pricing.outcome_service import OutcomeService
from workers.celery_app import celery_app
from workers.event_loop import run_async
from workers.task_database import get_task_session_maker

logger = get_logger(__name__)

WINDOW_DAYS = {"7d": 7, "14d": 14, "30d": 30}

# Outcomes asked for per batch.
BATCH_SIZE = 50

# The time one run has: 30 s less than Celery's soft time limit. A fetch is started only when the
# longest one (MAX_SALES_FETCH_SECONDS) still ends within it (_check_time); otherwise the run ends,
# and nothing is marked failed for it. The two longest fetches of an outcome fit (of a product in
# one store), so a run gets through one at least.
RUN_SECONDS = settings.CELERY_TASK_SOFT_TIME_LIMIT - 30

# The baseline a window is compared with: the product's sales in the days before the price change.
BASELINE_DAYS = 7

# How far back a store's orders can be read: the app has the read_orders scope, which reaches
# the last 60 days (all orders need read_all_orders). An older baseline or window is not asked
# for: the store would leave the older orders out of its answer without saying so. An outcome
# whose window starts earlier is marked failed, so none stays due for longer than this. A
# WooCommerce store has no such limit; its outcomes keep the same bound.
ORDER_HISTORY_DAYS = 60

# The window that labels an outcome: the same length as the baseline (BASELINE_DAYS), so the
# label compares like with like. The store's sales fetch
# (ShopifyOrdersMixin.fetch_product_sales_data) returns the sales of every order of the range or
# nothing: it reads up to 10,000 orders (MAX_ORDER_PAGES pages of 250) and returns None above
# that, or when one fetch cannot read them in MAX_SALES_FETCH_SECONDS without a delayed request
# (at 2 s a page, about 25 pages), or raises SalesDataUnavailableError when the sales may be read
# later (BUG-484 and its follow-up). It no longer stops at 1,000 orders without saying so. The
# 14- and 30-day windows record their revenue, units and lift only; the label stays the 7-day
# window's.
LABEL_WINDOW = "7d"

# An outcome whose sales cannot be read now (SalesDataUnavailableError) stays due for the next
# run until its window ended more than this many days ago; then it is marked failed, as an
# outcome whose sales cannot be read at all. Runs are nightly: about this many tries.
MAX_LATE_DAYS = 3

# A store of another status (paused, disconnected) is not asked. One in ERROR is, as by the
# product sync: its access token may well work (a failed sync leaves this status too).
ASKED_STATUSES = (IntegrationStatus.ACTIVE, IntegrationStatus.ERROR)


class _RunOutOfTimeError(Exception):
    """The run has no time left for another fetch (RUN_SECONDS): it ends."""


class _StoreUnavailableError(Exception):
    """A store of the outcome cannot answer in this run: `why` (a fixed text) says what failed."""

    def __init__(self, store_id: UUID, why: str) -> None:
        super().__init__(why)
        self.store_id = store_id
        self.why = why


class _Store(NamedTuple):
    """A store whose sales measure an outcome, and its id for the outcome's product."""

    integration: Integration
    external_product_id: str


class _Link(NamedTuple):
    """A link of the outcome's product to a store (_linked_stores)."""

    store: _Store
    enabled: bool  # sync_enabled: off once the product is gone from the store, or the link is turned off
    took_the_price: bool  # its last push came with the outcome's price, or after it


def _late(outcome: RecommendationOutcome, window: str) -> bool:
    """Due for longer than MAX_LATE_DAYS: its window ended more than MAX_LATE_DAYS days ago."""
    return datetime.now(UTC) - outcome.price_applied_at > timedelta(days=WINDOW_DAYS[window] + MAX_LATE_DAYS)


def _check_time(started: float) -> None:
    """_RunOutOfTimeError unless the longest fetch, started now, ends in the time of the run that began at `started`."""
    if monotonic() - started + MAX_SALES_FETCH_SECONDS > RUN_SECONDS:
        raise _RunOutOfTimeError


# ==============================================================================
# ASYNC IMPLEMENTATIONS
# ==============================================================================


async def _measure_outcomes(window: str):
    """
    Measure outcomes for a specific time window.

    Flow:
    1. Get outcomes due for this window (batches of 50, each outcome once in a run)
    2. For each outcome: fetch its baseline if it has none, then the window's sales
       from the merchant's stores
    3. Record the measurement, with the label if this window labels it (one commit)
    4. Repeat until no more outcomes are due

    An outcome that raises is rolled back and not tried again in this run; it is still due, so
    the next run retries it.

    An outcome whose store cannot answer now (SalesDataUnavailableError) is left for the
    next run, and so are the store's other outcomes of this run, unasked: a store that
    cannot answer costs a run one fetch, not one per outcome. Once its window ended more than
    MAX_LATE_DAYS ago it is marked failed instead, and it comes after the other outcomes of
    its batch: an outcome a store has not answered for nights does not hold up the others
    (due outcomes come oldest first, every merchant's together).

    A run without the time for another fetch (RUN_SECONDS) ends: the outcome it was at, rolled
    back, and those it did not get to stay due, the late ones too.
    """
    started = monotonic()
    session_maker = get_task_session_maker()
    total_measured = 0
    total_failed = 0
    total_skipped = 0
    # The stores (integration ids) that could not answer in this run (SalesDataUnavailableError).
    unavailable: set = set()
    out_of_time = False
    after: DueCursor | None = None  # the last outcome the batches so far returned

    async with session_maker() as db:
        measurement_service = OutcomeMeasurementService(db)
        outcome_service = OutcomeService(db)

        while not out_of_time:
            if after is not None:
                # Outcomes of a store that cannot answer need no fetch, whose own check would end the run.
                try:
                    _check_time(started)
                except _RunOutOfTimeError:
                    logger.info("[%s] No time left in this run for another batch", window)
                    break

            due = await measurement_service.get_outcomes_due_for_measurement(
                window=window, batch_size=BATCH_SIZE, after=after
            )
            if not due:
                break
            after = DueCursor.at(due[-1])  # now: a rollback expires the instance
            # Oldest first, those due for longer than MAX_LATE_DAYS last.
            outcome_ids = [outcome.id for outcome in sorted(due, key=lambda o: _late(o, window))]

            logger.info(f"[{window}] Processing batch of {len(outcome_ids)} outcomes")

            for outcome_id in outcome_ids:
                late = False
                try:
                    # From the identity map, or loaded again after a rollback.
                    outcome = await db.get(RecommendationOutcome, outcome_id)
                    # Read now: a rollback expires the instance.
                    late = _late(outcome, window)
                    stores = await _linked_stores(db, outcome)
                    for store in stores:
                        if store.integration.id in unavailable:
                            raise _StoreUnavailableError(store.integration.id, "its store could not answer earlier")

                    cost = await _product_cost(db, outcome)
                    baseline = None
                    if outcome.measurement_window_hours <= 0:
                        baseline = await _fetch_baseline(db, stores, outcome, started)
                    sales_data = await _fetch_sales_data(db, stores, outcome, window, started)

                    # Set once no store is asked any more. A query meanwhile would write the baseline and lock
                    # the row, and the commit for a lost credential would save it without its window.
                    if baseline is not None:
                        outcome_service.record_baseline(
                            outcome, baseline["revenue"], baseline["units"], hours=BASELINE_DAYS * 24
                        )
                    if outcome.margin_before is None:
                        outcome.margin_before = _margin(outcome.revenue_before, outcome.units_sold_before, cost)

                    # Where no sync noted the store's currency, only the orders say that they differ.
                    if baseline and sales_data and len({baseline["currency"], sales_data["currency"]} - {None}) > 1:
                        sales_data = None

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
                        margin=_margin(sales_data["revenue"], sales_data["units"], cost),
                    )
                    total_measured += 1

                except _RunOutOfTimeError:
                    await db.rollback()
                    total_skipped += 1
                    logger.info(
                        "[%s] No time left in this run for outcome %s: it and those after it are left for the next run",
                        window,
                        outcome_id,
                    )
                    out_of_time = True
                    break

                except _StoreUnavailableError as e:
                    await db.rollback()
                    unavailable.add(e.store_id)
                    if not late:
                        total_skipped += 1
                        logger.warning(
                            "[%s] Sales for outcome %s cannot be read now (%s): left for the next run",
                            window,
                            outcome_id,
                            e.why,
                        )
                        continue
                    total_failed += 1
                    try:
                        await measurement_service.mark_measurement_failed(outcome_id)
                    except SoftTimeLimitExceeded:
                        raise
                    except Exception as error:
                        await db.rollback()
                        logger.error("[%s] Error measuring outcome %s: %s", window, outcome_id, type(error).__name__)
                        continue
                    logger.warning(
                        "[%s] Sales for outcome %s cannot be read (%s) more than %d days after its window: marked failed",
                        window,
                        outcome_id,
                        e.why,
                        MAX_LATE_DAYS,
                    )

                except SoftTimeLimitExceeded:  # an Exception: the run is over, not this outcome
                    raise

                except Exception as e:
                    await db.rollback()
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


async def _linked_stores(db: AsyncSession, outcome: RecommendationOutcome) -> list[_Store]:
    """
    The stores whose sales measure the outcome: those of the merchant that took its price.
    Empty when its product is linked to none, or no longer to one of them.

    A price is pushed to every ACTIVE store its product is linked to (EcommercePushService), and
    its outcome names them (price_applied_in). All of them count, however they are connected now:
    the baseline and every window are then the sales of the same stores.

    An outcome from before BUG-1003 names none. Each link keeps when it last took a price, and
    those that did at the apply or later count. When no link says it took the price (its links are
    new since a reconnect), one store stands for them: see _preference.

    A store that took the price and was deleted from the app, or no longer has the product (its
    link is turned off: the product was deleted there, or a sync no longer found it; or it points
    to the product that was pushed there anew), leaves the outcome unmeasured: the other stores'
    sales are part of the outcome's, and its own cannot be read.

    One shop can be connected twice (its address typed another way): a product of it is read
    once (_product_in_its_shop), through the shop's connection that still has the product and can
    be asked (ASKED_STATUSES), an ACTIVE one before one in ERROR, and of equals the one that took
    the price (_stand_in_order).

    A price that Shopify and WooCommerce stores took is measured in all of them, as in several
    Shopify stores. Only the one store that stands in when no link took the price is still
    Shopify's before WooCommerce's (_preference).
    """
    statement = (
        select(
            Integration,
            ProductIntegrationLink.external_product_id,
            ProductIntegrationLink.last_price_push_at,
            ProductIntegrationLink.sync_enabled,
        )
        .join(ProductIntegrationLink, ProductIntegrationLink.integration_id == Integration.id)
        .where(
            Integration.user_id == outcome.user_id,
            ProductIntegrationLink.product_id == outcome.product_id,
        )
        # The ids: the sorts below keep this order between equals, so it has to be the same every time.
        .order_by(Integration.created_at, ProductIntegrationLink.created_at, Integration.id, ProductIntegrationLink.id)
    )
    # The push comes before price_applied_at, by less than the time an apply may take.
    apply_began = outcome.price_applied_at - APPLY_CLAIM_LEASE
    links = [
        _Link(
            _Store(row.Integration, row.external_product_id),
            row.sync_enabled,
            row.last_price_push_at is not None and row.last_price_push_at >= apply_began,
        )
        for row in (await db.execute(statement)).all()
    ]
    if outcome.price_applied_in:
        takers = _links_it_was_applied_through(outcome.price_applied_in, links)
    else:
        takers = [link for link in links if link.took_the_price]
        if not takers:
            return sorted((link.store for link in links if link.enabled), key=_preference)[:1]

    products = {_product_in_its_shop(link.store) for link in takers}
    if not products or products != {_product_in_its_shop(link.store) for link in takers if link.enabled}:
        logger.info(
            "A store that took the price of outcome %s was deleted from the app, or no longer has its product: "
            "not measured",
            outcome.id,
        )
        return []

    # Each product of a shop once: it has a link per variant, and its shop can be connected twice.
    stores: dict[tuple, _Store] = {}
    candidates = (link for link in links if link.enabled and _product_in_its_shop(link.store) in products)
    for link in sorted(candidates, key=_stand_in_order):
        stores.setdefault(_product_in_its_shop(link.store), link.store)
    return list(stores.values())


def _links_it_was_applied_through(stores: dict[str, list[str]], links: list[_Link]) -> list[_Link]:
    """
    The product's links to the `stores` that took the price (price_applied_in), under the ids it had
    there. Empty when one of them is left without, also one whose data Shopify had us erase: no ids are
    left of it (services/integration/shop_erasure.py).

    A store without any link may have been deleted from the app and connected again. A Shopify store is
    recognised by the product's id, which no other store has; a WooCommerce store is not.
    """
    takers = []
    for integration_id, external_product_ids in stores.items():
        if not external_product_ids:
            return []
        its_links = [link for link in links if str(link.store.integration.id) == integration_id]
        if not its_links:
            its_links = [link for link in links if link.store.integration.platform == EcommercePlatform.SHOPIFY]
        for external_product_id in external_product_ids:
            found = [link for link in its_links if link.store.external_product_id == external_product_id]
            if not found:
                return []
            takers += found
    return takers


def _product_in_its_shop(store: _Store) -> tuple:
    """The same for one product of one shop, whichever connection of the shop it is linked through."""
    integration, external_product_id = store
    if integration.platform == EcommercePlatform.SHOPIFY:
        return (external_product_id,)  # one of all Shopify's products
    # Every WooCommerce store counts its products from 1.
    return (store_address_identity(integration.store_url) or integration.store_url, external_product_id)


def _preference(store: _Store) -> tuple[bool, bool, bool]:
    """Sorts a product's stores: Shopify's, then ACTIVE ones, then those in ERROR."""
    integration = store.integration
    return (
        integration.platform != EcommercePlatform.SHOPIFY,
        integration.status not in ASKED_STATUSES,
        integration.status != IntegrationStatus.ACTIVE,
    )


def _stand_in_order(link: _Link) -> tuple[bool, bool, bool]:
    """Sorts the connections of one shop that have a product, as _preference sorts stores (those
    that can be asked, ACTIVE before ERROR), then the one that took the price before the others."""
    status = link.store.integration.status
    return (status not in ASKED_STATUSES, status != IntegrationStatus.ACTIVE, not link.took_the_price)


async def _fetch_sales_data(
    db: AsyncSession,
    stores: list[_Store],
    outcome: RecommendationOutcome,
    window: str,
    started: float,
) -> dict | None:
    """
    The product's sales in the window that starts when the outcome's price was applied
    (_fetch_sales_between). None, without asking, when that was more than ORDER_HISTORY_DAYS ago.
    """
    window_days = WINDOW_DAYS.get(window)
    if not window_days:
        return None

    window_start = outcome.price_applied_at
    if window_start < datetime.now(UTC) - timedelta(days=ORDER_HISTORY_DAYS):
        logger.warning(
            "[%s] The window of outcome %s started more than %d days ago: its orders can no longer all be read",
            window,
            outcome.id,
            ORDER_HISTORY_DAYS,
        )
        return None
    window_end = window_start + timedelta(days=window_days)
    return await _fetch_sales_between(db, stores, window_start, window_end, window, started)


async def _product_cost(db: AsyncSession, outcome: RecommendationOutcome) -> Decimal | None:
    """What the product costs the merchant, as stored now: the same for the periods one run measures."""
    return (await db.execute(select(Product.cost).where(Product.id == outcome.product_id))).scalar_one_or_none()


def _margin(revenue: Decimal, units: int, cost: Decimal | None) -> Decimal | None:
    """
    The margin of a period, as a share of its revenue (0.350 is 35%): what the units sold brought in
    over what they cost. A share because the columns hold three digits before the point, and because
    their readers print it as a percentage (ContextInjector).

    None, not measured: no cost is stored (0 is none, as for the recommendations), nothing was sold,
    or the loss is too many times the revenue for the column.
    """
    if not cost or revenue <= 0:
        return None
    margin = ((revenue - units * cost) / revenue).quantize(Decimal("0.001"))
    return margin if margin > -1000 else None


def _labels_outcome(outcome: RecommendationOutcome, window: str) -> bool:
    """
    Whether measuring `window` sets the outcome's outcome_score/outcome_label.

    An outcome is labelled once: by record_outcome's own 48-hour comparison when that was
    conclusive, otherwise by its 7-day window. So:
    - only LABEL_WINDOW labels; the 14- and 30-day windows keep the label (see LABEL_WINDOW);
    - only an outcome still INCONCLUSIVE (record_merchant_decision writes INCONCLUSIVE).
    """
    return window == LABEL_WINDOW and outcome.outcome_label == OutcomeLabel.INCONCLUSIVE


async def _fetch_baseline(
    db: AsyncSession,
    stores: list[_Store],
    outcome: RecommendationOutcome,
    started: float,
    now: datetime | None = None,
) -> dict | None:
    """
    The product's sales in the BASELINE_DAYS before the outcome's price change, or None.

    None when they can never be read (_fetch_sales_between), and without asking when those days
    start more than ORDER_HISTORY_DAYS ago (the store's answer would leave the older orders out).
    """
    now = now or datetime.now(UTC)
    baseline_end = outcome.price_applied_at
    baseline_start = baseline_end - timedelta(days=BASELINE_DAYS)
    if baseline_start < now - timedelta(days=ORDER_HISTORY_DAYS):
        return None
    # The store's range includes both ends: stop a second before the change, which the window counts.
    baseline_end -= timedelta(seconds=1)
    return await _fetch_sales_between(db, stores, baseline_start, baseline_end, "baseline", started)


async def _fetch_sales_between(
    db: AsyncSession, stores: list[_Store], window_start: datetime, window_end: datetime, window: str, started: float
) -> dict | None:
    """
    The product's sales in `stores` from window_start to window_end, added up: {revenue, units,
    currency} (`window` names it in the log; the currency is None when it is not known). All of the stores or none: part of the sales is no answer.

    None when they can never be read: there is no store to read them from (_linked_stores), the
    stores sell in different currencies (an amount in one is not added to an amount in another),
    a WooCommerce store sold the product in another currency than its own, or the fetch says so (see ShopifyOrdersMixin.fetch_product_sales_data and woocommerce_orders.py).
    _StoreUnavailableError when they cannot be read now and may be later: the fetch says so, a
    store is not connected, or its access token cannot be used, which a later refresh or a
    reconnect by the merchant can change.
    _RunOutOfTimeError when the run that began at `started` has no time to ask.
    """
    if not stores:
        logger.debug("No store to read the sales of the outcome's product from")
        return None
    currencies = {store_currency(store.integration.settings) for store in stores} - {None}
    if len(currencies) > 1:
        logger.info("[%s] The stores of the outcome's product sell in different currencies: not measured", window)
        return None
    revenue, units = Decimal("0"), 0
    for store in stores:
        try:
            sales_data = await _fetch_store_sales(db, store, window_start, window_end, window, started)
        except SalesDataUnavailableError as e:
            raise _StoreUnavailableError(store.integration.id, e.reason) from None
        if sales_data is None:
            return None
        currencies |= {sales_data.get("currency")} - {None}  # WooCommerce's: its orders'
        if len(currencies) > 1:
            logger.info("[%s] The outcome's product was sold in different currencies: not measured", window)
            return None
        revenue += sales_data["revenue"]
        units += sales_data["units"]
    return {"revenue": revenue, "units": units, "currency": next(iter(currencies), None)}


async def _fetch_store_sales(
    db: AsyncSession, store: _Store, window_start: datetime, window_end: datetime, window: str, started: float
) -> dict | None:
    """One store's sales of the product for _fetch_sales_between, None, or SalesDataUnavailableError."""
    integration, external_product_id = store
    if integration.status not in ASKED_STATUSES:
        raise SalesDataUnavailableError(SalesDataUnavailableError.NOT_CONNECTED)

    _check_time(started)  # before the token: its refresh is of no use without the fetch
    integration_id = integration.id
    access_token = None
    try:
        access_token = await get_access_token(db, integration, decrypt=credential_reader(integration, decrypt_token))
    except SoftTimeLimitExceeded:
        raise
    except Exception as e:
        # The type only. Not every reason passes by itself, but a reconnect ends each of them.
        logger.warning("The access token of integration %s cannot be used: %s", integration_id, type(e).__name__)
        if isinstance(e, CredentialsInvalidError):
            # This one does not pass, and the merchant can reconnect only a store in ERROR (BUG-012).
            await record_reconnect_required(db, integration)
            await db.commit()  # the store's row is locked until then
    if access_token is None:
        raise SalesDataUnavailableError(SalesDataUnavailableError.TOKEN_UNUSABLE)

    _check_time(started)  # after the token: its refresh takes time too
    service = ShopifyService() if integration.platform == EcommercePlatform.SHOPIFY else WooCommerceService()
    sales_data = await service.fetch_product_sales_data(
        store_url=integration.store_url,
        access_token=access_token,
        external_product_id=external_product_id,
        created_at_min=window_start.isoformat(),
        created_at_max=window_end.isoformat(),
    )

    if sales_data is None:
        logger.warning("[%s] The store returned no sales data for product %s", window, external_product_id)
        return None

    logger.info("[%s] The store returned the sales of product %s", window, external_product_id)
    return sales_data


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
    the stores and records revenue, units and margin.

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
