# backend/workers/tasks/pricing_tasks.py
"""
Pricing Tasks - Celery tasks for generating price recommendations.

These tasks run on a schedule to:
1. Generate recommendations for all products with active rules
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

Structure:
- Helpers: Session management and async utilities
- Async Implementations: Core business logic (prefixed with _)
- Celery Tasks: Public API that wraps async implementations
"""

# ==============================================================================
# IMPORTS
# ==============================================================================

import asyncio
from collections import defaultdict
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.logging import get_logger
from models.competitor_product import CompetitorProduct
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule
from models.product import Product
from models.user import User
from services.integration.store_currency import comparable_prices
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
    Generate recommendations for all products with active rules.

    Flow:
    1. Get all active pricing rules of open accounts
    2. Get products for users with rules
    3. Generate recommendations for matching products
    4. Auto-apply eligible recommendations (push to e-commerce)
    5. Expire old recommendations
    """
    session_maker = get_task_session_maker()

    async with session_maker() as db:
        # Step 1: Get all active pricing rules, of open accounts: the steps below go by their owners
        rules_stmt = (
            select(PricingRule)
            .join(User, User.id == PricingRule.user_id)
            .where(PricingRule.is_active, User.is_active.is_(True))
        )
        rules_result = await db.execute(rules_stmt)
        active_rules = list(rules_result.scalars().all())

        if not active_rules:
            logger.info("No active pricing rules found")
            return {
                "products_checked": 0,
                "recommendations_created": 0,
                "recommendations_expired": 0,
                "auto_applied": 0,
                "errors": 0,
            }

        # Step 2: Get all active products for users who have rules
        user_ids = list(set(rule.user_id for rule in active_rules))
        products_stmt = select(Product).where(Product.user_id.in_(user_ids)).where(Product.is_active)
        products_result = await db.execute(products_stmt)
        all_products = list(products_result.scalars().all())

        logger.info(f"Found {len(active_rules)} active rules, {len(all_products)} products")

        # Step 3: Filter products that match at least one of their owner's rules
        rules_of = defaultdict(list)
        for rule in active_rules:
            rules_of[rule.user_id].append(rule)
        products_to_check = [
            product
            for product in all_products
            if any(rule.applies_to_product(product.id, product.category) for rule in rules_of[product.user_id])
        ]

        logger.info(f"Checking {len(products_to_check)} products with matching rules")

        # Step 4: Generate recommendations
        recommendations_created = 0
        errors = 0

        # Plain values, read now: generate_recommendation may auto-apply, and a failed push
        # rolls the session back, which expires every instance loaded above (the products,
        # the rules, the recommendation it returns). Each product is loaded again by id
        # (session.get reloads an expired instance), and nothing read afterwards comes from
        # an instance: the prices are in RecommendationService's own log line.
        candidates = [(product.id, product.user_id, product.name) for product in products_to_check]
        # And no rule read above stays in the session: it would keep the values it has now, so a rule
        # the merchant changes during the run would set its old price for the products still to come.
        db.expunge_all()

        for product_id, owner_id, product_name in candidates:
            try:
                product = await db.get(Product, product_id)
                if product is None:  # deleted since it was read
                    continue
                service = RecommendationService(db)
                recommendation = await service.generate_recommendation(product=product, user_id=owner_id)

                if recommendation:
                    recommendations_created += 1
                    logger.info(f"Created recommendation for {product_name} ({product_id})")
            except Exception as e:
                errors += 1
                logger.error(f"Error generating recommendation for product {product_id}: {type(e).__name__}")
                await _reset_session(db)

        # Step 5: Process auto-approvals (push prices to e-commerce platforms)
        auto_applied = 0
        for user_id in user_ids:
            try:
                approval_service = ApprovalService(db)
                applied = await approval_service.process_auto_approvals(user_id)
                if applied:
                    auto_applied += len(applied)
                    logger.info(f"Auto-applied {len(applied)} recommendations for user {user_id}")
            except Exception as e:
                logger.error(f"Error processing auto-approvals for user {user_id}: {type(e).__name__}")
                await _reset_session(db)

        # Step 6: Expire old recommendations
        service = RecommendationService(db)
        expired_count = await service.expire_old_recommendations()

        logger.info(
            f"Recommendation generation complete: "
            f"{recommendations_created} created, {auto_applied} auto-applied, "
            f"{expired_count} expired, {errors} errors"
        )

        return {
            "products_checked": len(products_to_check),
            "recommendations_created": recommendations_created,
            "recommendations_expired": expired_count,
            "auto_applied": auto_applied,
            "errors": errors,
        }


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
                    "message": "No rule matched or no price change needed",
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
    1. Get all active competitor products whose price is in the currency of the merchant's store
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
            if not cp.current_price or not cp.product_id:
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
    Generate pricing recommendations for all products with active rules.

    Scheduled: Runs hourly
    """
    return run_async(_generate_all_recommendations())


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

    Scheduled: Runs daily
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
