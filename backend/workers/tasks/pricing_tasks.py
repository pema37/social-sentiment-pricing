# backend/workers/tasks/pricing_tasks.py
"""
Pricing Tasks - Celery tasks for generating price recommendations.

These tasks run on a schedule to:
1. Generate recommendations for the products an active rule applies to, one job per merchant
2. Expire old recommendations
3. Check competitor prices and trigger alerts
4. Apply stuck recommendations that failed to push

IMPORTANT: Each task creates its own database session to avoid event loop
conflicts when running in Celery's forked worker processes.

CHANGED (2026-12-10): tasks run on the worker process's persistent event loop
(workers/event_loop.run_async, shared by every task module). This module used to run
each task on a new loop, made current and closed afterwards, which left a closed loop
current for the ingestion and sync tasks that share the process (BUG-388).

FIXED (2026-12-10): the batch loops read no attribute of an ORM instance once a price
apply may have failed: a failed push rolls the session back, which expires every
instance loaded in it, and reading an expired attribute outside the session's own calls
raises MissingGreenlet. That error, raised again inside the except branch, aborted the
whole batch at the first failed push.

FIXED (2026-12-11, round 2b, pricing-r3-7): apply_stuck_recommendations applies through
ApprovalService.apply_price(..., automatic=True), with the checks of every automatic apply
(it took the merchant's path, without them), first gives back the claims of applies that
never finished (ApprovalService.recover_expired_claims), reports each failure by its error
code or the exception's type (not its text), and is scheduled (every 15 minutes, see
workers/celery_app.py).

FIXED (2026-12-11, round 2b fix pass): the daily limit of price changes holds its applies
back too (DAILY_LIMIT_REACHED: skipped, back to the merchant), and a recommendation refused
before its claim for another reason (OUT_OF_BOUNDS) goes back to the merchant instead of
failing again every run.

FIXED (2026-12-16, apply-b): generate_recommendation_for_product returned {"error": str(e)}
when the generation raised, and the generation tasks logged the exception's text, which can
carry SQL and its parameters, a store's answer or a token. The result is a fixed text with the
exception's type, and the log lines name the type only. The other results carry counts, error
codes and exception types.

FIXED (2026-12-23, cross): check_competitor_prices queued a product's generation once per
competitor whose price is far from it (the copies ran side by side, and each could make and
apply a price), and for products the merchant had deactivated too. Now once per active product.

FIXED (2026-12-24): the tasks worked on for a closed or deactivated account: a recommendation
every hour, and its automatic applies. What belongs to one is left out in the queries (the other
half of BUG-812, which disconnects its stores).

FIXED (2026-12-29): the hourly job queues one job per merchant (generate_recommendations_for_merchant).
- BUG-1004: it did every merchant's products itself, always in the same order, until Celery's time
  limit ended it: the products after that were never looked at, no automatic apply came after them,
  and one merchant's slow store held up all the others.
- BUG-931: the pending recommendations of a merchant without an active rule were not looked at again
  after the merchant had switched automatic approval on.
- BUG-1041: a merchant's own Generate for a long catalogue runs here too, not in the request.

Structure:
- Helpers: Session management and async utilities
- Async Implementations: Core business logic (prefixed with _)
- Celery Tasks: Public API that wraps async implementations
"""

# ==============================================================================
# IMPORTS
# ==============================================================================

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import UUID, uuid4

from sqlalchemy import and_, exists, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.config import settings
from core.logging import get_logger
from models.competitor_product import CompetitorProduct
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule
from models.pricing_settings import PricingSettings
from models.product import Product
from models.user import User
from services.integration.store_currency import comparable_prices
from services.pricing import generation_runs
from services.pricing.approval_service import ApprovalError, ApprovalService
from services.pricing.recommendation_service import RecommendationService
from workers.celery_app import celery_app
from workers.event_loop import run_async
from workers.task_database import get_task_session_maker

logger = get_logger(__name__)

# How many AUTO_APPROVED recommendations one run of apply_stuck_recommendations applies at
# most, oldest first: each is a push to the merchant's stores, under Celery's soft time limit
# (an apply the limit stops keeps its claim if a store may have the price; a later run's
# recovery hands it to the merchant once the claim's lease is over). The rest wait for the
# next run, 15 minutes later.
_STUCK_BATCH_LIMIT = 25

# What apply_stuck_recommendations counts as skipped, not failed: the automatic checks or the
# daily limit of price changes left the recommendation for the merchant (back to PENDING),
# another apply holds it, or it is no longer applicable as it was read (applied, or a claim
# that expired: the recovery's).
_LEFT_ALONE = ("REQUIRES_REVIEW", "DAILY_LIMIT_REACHED", "APPLY_IN_PROGRESS", "INVALID_STATUS")

# The result of generate_recommendation_for_product when the generation raised: a fixed text,
# with the exception's type beside it (apply-b, 2026-12-16).
_GENERATION_FAILED = "Could not generate a recommendation for this product."

# The time one job has for a merchant, in seconds: a quarter of Celery's soft time limit. The product
# or the automatic apply it is at then has the rest, since a store may be slow to answer; and with a
# merchant in each of the worker's processes, a job of another kind soon finds one free.
MERCHANT_RUN_SECONDS = settings.CELERY_TASK_SOFT_TIME_LIMIT / 4

# The hourly run ends this long before the next one, which else finds a merchant's last product at work.
_BEFORE_THE_NEXT_RUN = timedelta(minutes=2)

# An hourly run may not get to the end of its lists. So that it is not always the same ones that are
# left out, each hour begins this part of the list's length further on than the hour before: within a
# few hours every part has been at the front. One number for the list of merchants (the golden ratio)
# and another for the lists of one merchant (the square root of 2): with the same one, a merchant who
# gets a turn only every few hours would find the same products at the front each time.
_MERCHANTS_STEP = 0.618033988749895
_OWN_LISTS_STEP = 0.414213562373095

# The hourly jobs, one per merchant, wait behind every other job: Redis gives those with the lowest
# number first, and a job without one has 0.
_HOURLY_PRIORITY = 6

# A run the merchant asked for that finds another job at work on their products comes back after this
# many seconds.
_COMES_BACK_AFTER = 30


# ==============================================================================
# HELPERS
# ==============================================================================


async def _reset_session(db: AsyncSession) -> None:
    """
    Roll back whatever a failed item of a batch left in the session, so that the next
    item starts clean: a failed flush or commit leaves the session refusing every further
    call (PendingRollbackError) until rollback() is called. Each item commits its own
    work, so this discards only the failed item's. Never raises.
    """
    try:
        await db.rollback()
    except Exception as e:
        logger.warning(f"Rollback after a failed item failed: {type(e).__name__}")


# ==============================================================================
# ASYNC IMPLEMENTATIONS (Core Business Logic)
# ==============================================================================


async def _generate_all_recommendations():
    """
    The hourly run: one job for each merchant there is work for (_merchants_with_work), which end
    before the next hourly run, then the recommendations whose time is over are expired.

    A slow worker may not get to all of them within the hour, so each run begins with another one.
    """
    until = _end_of_hourly_run()
    session_maker = get_task_session_maker()

    async with session_maker() as db:
        merchants = await _merchants_with_work(db)
        await db.commit()  # nothing is read while the queue answers

        queued = 0
        errors = 0
        for merchant in _rotated(merchants, until, _MERCHANTS_STEP):
            if not _queue_merchant_job(merchant, until, _Place()):
                errors += 1
                break  # the queue does not answer: not for the next merchant either
            queued += 1
            await asyncio.sleep(0)  # as in _check_competitor_prices

        expired_count = await RecommendationService(db).expire_old_recommendations()

    logger.info(f"Hourly run: {queued} of {len(merchants)} merchants queued, {expired_count} recommendations expired")
    return {"merchants_queued": queued, "recommendations_expired": expired_count, "errors": errors}


async def _merchants_with_work(db: AsyncSession) -> list[UUID]:
    """
    The open accounts with an active pricing rule, and those with automatic approval switched on and
    a pending recommendation: a setting changed, or a cooldown over, may let it through by now.
    """
    has_a_rule = exists().where(PricingRule.user_id == User.id, PricingRule.is_active)
    approves_automatically = exists().where(PricingSettings.user_id == User.id, PricingSettings.auto_approve_enabled)
    has_a_pending_one = exists().where(
        PriceRecommendation.user_id == User.id,
        PriceRecommendation.status == RecommendationStatus.PENDING,
        PriceRecommendation.valid_until >= datetime.now(UTC),
    )
    result = await db.execute(
        select(User.id).where(
            User.is_active.is_(True), or_(has_a_rule, and_(approves_automatically, has_a_pending_one))
        )
    )
    return list(result.scalars().all())


def _end_of_hourly_run() -> datetime:
    """Shortly before the next full hour. In the last minutes of an hour, that of the coming run."""
    hour = (datetime.now(UTC) + timedelta(minutes=3)).replace(minute=0, second=0, microsecond=0)
    return hour + timedelta(hours=1) - _BEFORE_THE_NEXT_RUN


def _begins_at(until: datetime, step: float) -> float:
    """Where in a list the run that ends at `until` begins, as a part of the list's length."""
    return until.timestamp() // 3600 * step % 1


def _rotated(ids: list[UUID], until: datetime, step: float) -> list[UUID]:
    """The ids in their order, from where this hour begins on and round to it."""
    ids = sorted(ids)
    start = int(len(ids) * _begins_at(until, step))
    return ids[start:] + ids[:start]


@dataclass
class _Place:
    """How far a run over a merchant's products has come. It goes from job to job, as arguments."""

    pending: bool = True  # the pending recommendations are still to be looked at
    first: str | None = None  # the product the run began with
    after: str | None = None  # the last one it has begun

    def still_to_do(self, products: list[UUID], until: datetime) -> list[UUID]:
        """
        Those of `products` the run has not begun yet, in its order: by their ids, from `first` on and
        round to it. It goes by the ids alone, because every job reads the products anew.
        """
        if self.first is None:
            products = _rotated(products, until, _OWN_LISTS_STEP)
            self.first = str(products[0]) if products else None
            return products
        first = UUID(self.first)
        in_order = sorted(products, key=lambda product: (product < first, product))
        if self.after is None:
            return in_order
        after = UUID(self.after)
        return [product for product in in_order if (product < first, product) > (after < first, after)]


def _queue_merchant_job(
    merchant: UUID, until: datetime, place: _Place, *, own_run: str | None = None, countdown: int | None = None
) -> bool:
    """
    Queue a job of the merchant's run: of the hourly one, or of the one they asked for (its id). It
    expires with the run. False when the run's time is over, or the queue does not take the job.
    """
    seconds_left = int((until - datetime.now(UTC)).total_seconds())
    if seconds_left <= 0:
        return False
    options = {"countdown": countdown} if own_run else {"priority": _HOURLY_PRIORITY}
    try:
        generate_recommendations_for_merchant.apply_async(
            args=[str(merchant)],
            kwargs={
                "until": until.isoformat(),
                "requested_by_merchant": own_run is not None,
                "run_id": own_run,
                **asdict(place),
            },
            expires=min(seconds_left, generation_runs.QUEUED_SECONDS),
            ignore_result=True,
            **options,
        )
    except Exception as e:
        logger.error(f"The next job for merchant {merchant} could not be queued: {type(e).__name__}")
        return False
    return True


async def _generate_recommendations_for_merchant(
    user_id: str, job_id: str, until: str | None, requested_by_merchant: bool, run_id: str | None, place: _Place
):
    """
    One job of a run over a merchant's products.

    The hourly run looks at the pending recommendations first and then at the products an active rule
    applies to (_work_through). A run the merchant asked for looks at products only, also those with
    just a competitor's price, as generate-all does for a short catalogue.

    A job works for MERCHANT_RUN_SECONDS, gives the merchant free and queues the run's next job for
    what is left. The run ends when nothing is, or at `until`. Every product comes once in a run: one
    that Celery's time limit cuts off is not tried again.

    Only one job at a time works on a merchant's products (generation_runs.AT_WORK). A job of the
    hourly run that finds the merchant busy, or that they have asked for a run, ends quietly: the
    next hourly run comes. The run the merchant asked for waits until the other job is done. The mark
    names the Celery job, so a job that is delivered again after its worker has died takes it at once.
    """
    merchant = UUID(user_id)
    ends = datetime.fromisoformat(until) if until else _end_of_hourly_run()
    own_run = (run_id or job_id) if requested_by_merchant else None
    stop_at = monotonic() + MERCHANT_RUN_SECONDS

    try:
        if own_run is None:
            if await generation_runs.is_taken(generation_runs.ASKED, merchant):
                return {"skipped": "the merchant has asked for a run"}
        elif not await generation_runs.take(generation_runs.ASKED, merchant, own_run, generation_runs.AT_WORK_SECONDS):
            return {"skipped": "the merchant has asked for another run"}
        free = await generation_runs.take(generation_runs.AT_WORK, merchant, job_id, generation_runs.AT_WORK_SECONDS)
    except generation_runs.MarksUnavailableError:
        free = False
    if not free:
        if own_run:
            await _queue_next_job(merchant, ends, place, own_run, countdown=_COMES_BACK_AFTER)
        return {"skipped": "another job is at work for the merchant"}

    counts = {"products_checked": 0, "recommendations_created": 0, "auto_applied": 0, "errors": 0}
    began_at = replace(place)
    finished = False
    try:
        async with get_task_session_maker()() as db:
            finished = await _work_through(
                db, merchant, place, ends, counts, lambda: monotonic() < stop_at and datetime.now(UTC) < ends, own_run
            )
    finally:
        await generation_runs.give_back(generation_runs.AT_WORK, merchant, job_id)
        # Not after a job that came no further: whatever stopped it would stop the next one too
        if not finished and place != began_at:
            await _queue_next_job(merchant, ends, place, own_run)
        elif own_run:
            await generation_runs.give_back(generation_runs.ASKED, merchant, own_run)

    logger.info(
        f"Merchant {merchant}: {counts['products_checked']} products checked, "
        f"{counts['recommendations_created']} recommendations created, {counts['auto_applied']} auto-applied, "
        f"{counts['errors']} errors{'' if finished else ', more to do'}"
    )
    return counts


async def _queue_next_job(
    merchant: UUID, until: datetime, place: _Place, own_run: str | None, countdown: int | None = None
) -> None:
    """Queue the run's next job. The mark of a run the merchant asked for waits with it, or goes."""
    if own_run:
        with contextlib.suppress(generation_runs.MarksUnavailableError):
            await generation_runs.take(generation_runs.ASKED, merchant, own_run, generation_runs.WAITING_SECONDS)
    queued = _queue_merchant_job(merchant, until, place, own_run=own_run, countdown=countdown)
    if own_run and not queued:
        await generation_runs.give_back(generation_runs.ASKED, merchant, own_run)


async def _work_through(
    db: AsyncSession,
    merchant: UUID,
    place: _Place,
    until: datetime,
    counts: dict[str, int],
    keep_going: Callable[[], bool],
    own_run: str | None,
) -> bool:
    """
    Do what is left of the run, from `place` on, while `keep_going` says so. True when nothing is left.

    `place` moves on before each step begins, not after it: a step that is cut off is not repeated.
    """
    is_open = await db.execute(select(User.is_active).where(User.id == merchant))
    if not is_open.scalars().first():
        return True

    if place.pending:
        place.pending = False
        # What the run's first job has no time for waits for the next hourly run
        if own_run is None:
            try:
                applied = await ApprovalService(db).process_auto_approvals(
                    merchant, keep_going=keep_going, begin_at=_begins_at(until, _OWN_LISTS_STEP)
                )
                counts["auto_applied"] += len(applied)
            except Exception as e:
                logger.error(f"Error processing auto-approvals for user {merchant}: {type(e).__name__}")
                await _reset_session(db)

    products = await generation_runs.products_covered(db, merchant, with_competitor_prices=own_run is not None)
    for product_id in place.still_to_do(products, until):
        if not keep_going():
            return False
        place.after = str(product_id)
        counts["products_checked"] += 1
        try:
            # Nothing stays in the session from one product to the next: a rule would keep the values
            # it had, and one the merchant changes during the run would set its old price for the rest.
            db.expunge_all()
            result = await db.execute(
                select(Product)
                .join(User, User.id == Product.user_id)
                .where(Product.id == product_id, Product.is_active, User.is_active.is_(True))
            )
            product = result.scalars().first()
            if product is None:  # deleted or switched off, or the account closed, since the list was read
                continue
            # Read now: generate_recommendation may auto-apply, and a failed push rolls the session
            # back, which expires every instance in it.
            name = product.name
            recommendation = await RecommendationService(db).generate_recommendation(
                product=product, user_id=merchant, requested_by_merchant=own_run is not None
            )
            if recommendation:
                counts["recommendations_created"] += 1
                logger.info(f"Created recommendation for {name} ({product_id})")
        except Exception as e:
            counts["errors"] += 1
            logger.error(f"Error generating recommendation for product {product_id}: {type(e).__name__}")
            await _reset_session(db)
    return True


async def _generate_recommendation_for_product(product_id: str, user_id: str):
    """
    Generate recommendation for a single product.

    Called manually or triggered by events like:
    - Competitor price change detected
    - Significant sentiment change
    - Manual user request
    """
    session_maker = get_task_session_maker()

    async with session_maker() as db:
        # Get the product, unless its owner's account was closed since this was queued
        stmt = (
            select(Product)
            .join(User, User.id == Product.user_id)
            .where(Product.id == UUID(product_id), User.is_active.is_(True))
        )
        result = await db.execute(stmt)
        product = result.scalars().first()

        if not product:
            logger.warning(f"Product {product_id} not found, or its account is closed")
            return {"error": "Product not found"}

        try:
            service = RecommendationService(db)
            recommendation = await service.generate_recommendation(product=product, user_id=UUID(user_id))

            if recommendation:
                # Read again: a failed auto-apply inside generate_recommendation rolls the
                # session back, which expires both instances (reading them as they are
                # would raise MissingGreenlet).
                await db.refresh(product)
                await db.refresh(recommendation)
                logger.info(
                    f"Created recommendation for {product.name}: "
                    f"${product.current_price} -> ${recommendation.recommended_price}"
                )
                return {
                    "success": True,
                    "recommendation_id": str(recommendation.id),
                    "current_price": str(product.current_price),
                    "recommended_price": str(recommendation.recommended_price),
                    "change_percent": str(recommendation.change_percent),
                }
            else:
                return {
                    "success": True,
                    "recommendation_id": None,
                    "message": "No rule gave a price or no price change needed",
                }

        except Exception as e:
            # The exception's text can carry SQL and its parameters, a store's answer or a
            # token: the task result (which a task-status answer can show) and the log carry
            # its type only (apply-b, 2026-12-16: the result was {"error": str(e)}).
            logger.error(f"Error generating recommendation for product {product_id}: {type(e).__name__}")
            return {"success": False, "error": _GENERATION_FAILED, "error_type": type(e).__name__}


async def _check_competitor_prices():
    """
    Check for competitor price changes and trigger recommendations.

    Flow:
    1. Get all active competitor products whose price is in the currency of the merchant's store, and not too old
    2. Compare with the prices of our active products of open accounts
    3. Trigger recommendation generation for significant changes (>5%), once per product: a
       generation reads the prices of all its competitors
    """
    session_maker = get_task_session_maker()

    async with session_maker() as db:
        # Get all active competitor products
        stmt = select(CompetitorProduct).where(CompetitorProduct.is_active)
        result = await db.execute(stmt)
        # Without those in another currency than the merchant's store (BUG-625).
        competitor_products = await comparable_prices(db, result.scalars().all())

        logger.info(f"Checking {len(competitor_products)} competitor products")

        # Batch load all related active products in one query
        product_ids = {cp.product_id for cp in competitor_products if cp.product_id}
        if product_ids:
            products_result = await db.execute(
                select(Product)
                .join(User, User.id == Product.user_id)
                .where(Product.id.in_(product_ids), Product.is_active, User.is_active.is_(True))
            )
            products_map = {p.id: p for p in products_result.scalars().all()}
        else:
            products_map = {}

        significant_changes = 0
        queued: set[UUID] = set()

        for cp in competitor_products:
            if not cp.current_price or not cp.product_id or cp.price_too_old:
                continue

            our_product = products_map.get(cp.product_id)

            if not our_product or not our_product.current_price:
                continue

            price_diff_pct = abs((cp.current_price - our_product.current_price) / our_product.current_price * 100)

            # Trigger recommendation for significant differences
            if price_diff_pct > 5:
                significant_changes += 1
                logger.info(
                    f"Significant price difference detected: "
                    f"{our_product.name} (${our_product.current_price}) vs "
                    f"competitor (${cp.current_price}) - {price_diff_pct:.1f}%"
                )

                # Queue recommendation generation
                if our_product.id not in queued:
                    queued.add(our_product.id)
                    generate_recommendation_for_product.delay(str(our_product.id), str(our_product.user_id))
                    # Queueing never waits: without this, a run of many thousands could only be
                    # ended by the hard time limit, which kills the process (workers/event_loop.py).
                    await asyncio.sleep(0)

        return {"competitor_products_checked": len(competitor_products), "significant_changes": significant_changes}


async def _expire_recommendations():
    """Expire old pending recommendations past their valid_until date."""
    session_maker = get_task_session_maker()

    async with session_maker() as db:
        service = RecommendationService(db)
        expired_count = await service.expire_old_recommendations()

        logger.info(f"Expired {expired_count} old recommendations")

        return {"expired_count": expired_count}


async def _apply_stuck_recommendations():
    """
    Recover and apply the recommendations an automatic apply left behind.

    1. The claims of applies that never finished, older than APPLY_CLAIM_LEASE, are given
       back (ApprovalService.recover_expired_claims): the recommendation goes back to
       PENDING with a note, for the merchant, since the store may have the price already.
       Such a recommendation is never applied again automatically.
    2. The AUTO_APPROVED recommendations never claimed (approved for an automatic apply that
       did not happen) are applied as an automatic apply does it:
       apply_price(..., automatic=True) runs the automatic checks first (Auto-Pricing
       opt-in, the price unchanged, the approval settings, price volatility), then the daily
       limit of price changes and the min/max bounds. Those refused there, and those whose
       push fails, go back to PENDING, for the merchant: no later run tries them again. At
       most _STUCK_BATCH_LIMIT per run, oldest first. Those of a closed account are left alone.

    Until 2026-12-11 (pricing-r3-7) step 2 went through apply_price(id, owner): the
    merchant's path, without the automatic checks; step 1 did not exist; each failure was
    reported by the exception's text; and nothing scheduled the task. Until the round 2b fix
    pass it applied past the daily limit, and a recommendation refused for its bounds stayed
    AUTO_APPROVED and failed every run.

    Returns the counts (found, applied, skipped, failed, recovered) and up to 10 errors,
    each {"id", "error"}: the ApprovalError's code, or "Unexpected error (<type>)".
    """
    session_maker = get_task_session_maker()

    async with session_maker() as db:
        recovered = 0
        try:
            recovered = await ApprovalService(db).recover_expired_claims()
        except Exception:
            logger.exception("Could not give back the expired apply claims")
            await _reset_session(db)

        # Plain ids, read now: a failed push makes apply_price roll the session back, which
        # expires every instance loaded in the session.
        stmt = (
            select(PriceRecommendation.id, PriceRecommendation.user_id)
            .join(User, User.id == PriceRecommendation.user_id)
            .where(PriceRecommendation.status == RecommendationStatus.AUTO_APPROVED)
            .where(PriceRecommendation.applied_at.is_(None), User.is_active.is_(True))
            .order_by(PriceRecommendation.created_at)
            .limit(_STUCK_BATCH_LIMIT)
        )
        to_apply = list((await db.execute(stmt)).all())

        logger.info(
            f"Found {len(to_apply)} stuck AUTO_APPROVED recommendations ({recovered} expired claims given back)"
        )

        applied = 0
        skipped = 0
        failed = 0
        errors_detail = []

        for rec_id, owner_id in to_apply:
            try:
                approval_service = ApprovalService(db)
                await approval_service.apply_price(rec_id, owner_id, automatic=True)
                applied += 1
                logger.info(f"Applied stuck recommendation {rec_id}")
            except ApprovalError as e:
                if e.error_code in _LEFT_ALONE:
                    skipped += 1
                    logger.info(f"Stuck recommendation {rec_id} not applied: [{e.error_code}] {e.message}")
                else:
                    failed += 1
                    errors_detail.append({"id": str(rec_id), "error": e.error_code})
                    logger.warning(f"Failed to apply {rec_id}: [{e.error_code}] {e.message}")
                await _reset_session(db)
            except Exception as e:
                # The exception's text can carry SQL and its parameters: logged, not returned.
                failed += 1
                errors_detail.append({"id": str(rec_id), "error": f"Unexpected error ({type(e).__name__})"})
                logger.exception(f"Unexpected error applying stuck recommendation {rec_id}")
                await _reset_session(db)

        return {
            "found": len(to_apply),
            "applied": applied,
            "skipped": skipped,
            "failed": failed,
            "recovered": recovered,
            "errors": errors_detail[:10],  # Limit error details
        }


# ==============================================================================
# CELERY TASKS (Public API)
# ==============================================================================


@celery_app.task(name="workers.tasks.pricing_tasks.generate_all_recommendations")
def generate_all_recommendations():
    """
    Queue generate_recommendations_for_merchant for every merchant there is work for, and expire old
    recommendations.

    Scheduled: Runs hourly
    """
    return run_async(_generate_all_recommendations())


@celery_app.task(bind=True, name="workers.tasks.pricing_tasks.generate_recommendations_for_merchant")
def generate_recommendations_for_merchant(
    self,
    user_id: str,
    until: str | None = None,
    requested_by_merchant: bool = False,
    run_id: str | None = None,
    pending: bool = True,
    first: str | None = None,
    after: str | None = None,
):
    """
    Look at a merchant's pending recommendations and products, for a few minutes, then queue itself
    for the rest (_generate_recommendations_for_merchant).

    Triggered by: the hourly run, and a merchant's own Generate for a long catalogue
    (requested_by_merchant, generation_runs.start_own_run). `until` (ISO 8601) is when the run ends,
    by default the current hourly run's end; the arguments after it are for the runs alone.
    """
    place = _Place(pending, first, after)
    job_id = self.request.id or uuid4().hex
    return run_async(
        _generate_recommendations_for_merchant(user_id, job_id, until, requested_by_merchant, run_id, place)
    )


@celery_app.task(name="workers.tasks.pricing_tasks.generate_recommendation_for_product")
def generate_recommendation_for_product(product_id: str, user_id: str):
    """
    Generate recommendation for a specific product.

    Triggered by: Competitor price changes, sentiment changes, manual request

    A generation that raises returns {"success": False, "error": <a fixed text>,
    "error_type": <the exception's type>}, never the exception's text (apply-b, 2026-12-16).
    """
    return run_async(_generate_recommendation_for_product(product_id, user_id))


@celery_app.task(name="workers.tasks.pricing_tasks.check_competitor_prices")
def check_competitor_prices():
    """
    Check for competitor price changes and trigger recommendations.

    Scheduled: Runs every 30 minutes
    """
    return run_async(_check_competitor_prices())


@celery_app.task(name="workers.tasks.pricing_tasks.expire_recommendations")
def expire_recommendations():
    """
    Expire old pending recommendations.

    Scheduled: Runs every 6 hours
    """
    return run_async(_expire_recommendations())


@celery_app.task(name="workers.tasks.pricing_tasks.apply_stuck_recommendations")
def apply_stuck_recommendations():
    """
    Give back the claims of applies that never finished, then apply the recommendations
    stuck in AUTO_APPROVED status, as an automatic apply (see _apply_stuck_recommendations).

    Scheduled: every 15 minutes (since 2026-12-11)
    """
    return run_async(_apply_stuck_recommendations())
