# backend/api/v1/routes/pricing/_generation_endpoints.py
"""
Recommendation generation and diagnostic endpoints.

FIX (2026-01-27): generate-all now includes products with competitor links,
not just products with active rules. This enables WooCommerce products to
get competitor-based recommendations even without explicit pricing rules.

FIX (2026-12-11, round 2b, pricing-r3-9): generate-all and diagnose answer with fixed
texts where they answered with an exception's text (str(e): for a database error, the
SQL and its parameters); the exception is logged.

FIX (2026-12-21, review C1/C-M1/E2): the merchant asks for what these routes generate, so they
pass requested_by_merchant=True: the merchant's global cooldown holds back the scheduled
generation only (RecommendationService.generate_recommendation).

FIX (2026-12-23, BUG-922): generate-all and diagnose found a rule by its product_id only, and
missed the rules for all products, a list of products and categories. Both choose as the hourly
task does now (PricingRule.applies_to_product; workers/tasks/pricing_tasks.py).

FIX (2026-12-23, BUG-921): diagnose answered 500 for a product with an active competitor: it read
CompetitorProduct.last_checked_at, which the model did not have then. Until 2026-12-31 "last_checked_at" in
its answer was last_price_update, the time the scraper stored the price; now it says both.

FIX (2026-12-23, review F6, BUG-971): generate-all's answer says which recommendations were applied
at once: "status" in each result with a recommendation, and "recommendations_applied".

FIX (2026-12-24): diagnose names a rule's cooldown for this product (RuleEvaluator.cooldown_ends)
and the price position that holds a competitor rule back, and no longer calls a competitor rule
without a competitor faulty: it goes by the lowest price. It names a rule that matches and is passed
over, because its action gives no price, and one that it cannot check (2026-12-29).

FIX (2026-12-29, BUG-1041): generate-all queues a long catalogue instead of working on it in the
request.

FIX (2026-12-29, BUG-520): diagnose says when the merchant's minimum margin leaves no price, or no
lower one (_margin_issues).

FIX (2026-12-30): diagnose called a rule's competitor not linked when the engine finds it by its name.

FIX (2026-12-31, BUG-1039): diagnose stores nothing. The recommendation it made was pending, so the next
hourly run could apply it, and it held back the next one. It shows what a generation would recommend now
(RecommendationService.preview_recommendation), and names what stops one: a pending recommendation, and for
the hourly run the cooldown of all rules and a product that is switched off.
"""

import contextlib
import logging
from decimal import Decimal
from time import monotonic
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.rate_limit import ANALYSIS_RATE_LIMIT, limiter
from db.session import get_session
from models.competitor import Competitor
from models.competitor_product import PRICE_LASTS, CompetitorProduct
from models.price_recommendation import RecommendationStatus
from models.pricing_rule import PricingRule, RuleType
from models.product import Product
from models.user import User
from schemas.pricing import PriceRecommendationResponse
from services.integration.store_currency import can_be_compared, product_currencies
from services.pricing import generation_runs
from services.pricing.price_sync_service import PriceSyncService
from services.pricing.recommendation_helpers import (
    gives_no_price,
    margin_conflict,
    margin_floor,
    margin_floor_text,
)
from services.pricing.recommendation_service import RecommendationService
from services.pricing.rule_evaluator import MarketSignals, RuleEvaluator, in_force
from services.pricing.settings_service import SettingsService
from services.pricing.signal_processor import SignalProcessor

router = APIRouter()
logger = logging.getLogger(__name__)

# What the answers say when a step failed: the exception itself is logged, never returned.
_SIGNALS_FAILED = "Could not gather the market signals."
_GENERATION_FAILED = "Could not generate a recommendation for this product."

# generate-all works on this many products while the merchant waits. A longer catalogue is queued.
_IN_THE_REQUEST = 25
# It renews its marks (generation_runs) after this many seconds: a slow store must not outlast them.
_MARKS_RENEWED_AFTER = 60

# How the diagnosis puts a rule's price position.
_POSITION_TEXT = {"below": "below", "match": "about the same as", "above": "above"}


async def _waiting_issues(service: RecommendationService, product: Product) -> tuple[list[str], bool]:
    """What stops a generation for the product, whatever its rules say, and whether it stops the merchant's too."""
    issues = []
    pending = await service.get_pending_recommendations(product.user_id, product.id, limit=1)
    for waiting in pending:
        issues.append(
            f"PENDING_RECOMMENDATION: The recommendation of {waiting.recommended_price} from "
            f"{waiting.created_at.isoformat()} ({waiting.id}) waits for a decision until "
            f"{waiting.valid_until.isoformat()}. No other one is made until then"
        )
    if not product.is_active:
        issues.append("PRODUCT_NOT_ACTIVE: This product is switched off, so no run looks at it")
    elif held_back := await service._held_back_by_cooldown(product.id, product.user_id):
        issues.append(f"HOURLY_RUN_WAITS: The hourly run recommends nothing for this product now, because {held_back}")
    return issues, bool(pending)


async def _why_nothing(service: RecommendationService, product: Product, signals: MarketSignals) -> str:
    """Why a generation would recommend nothing, in the order in which it asks."""
    if not product.current_price:
        return "The product has no price to change"
    rule, _ = await service.rule_evaluator.find_matching_rule(product, product.user_id, signals)
    if rule is not None:
        return f"Rule '{rule.name}' matches, and within the price limits it gives the price the product has already"
    return f"No active rule gives a price now, and {service.competitor_fallback.why_nothing(product, signals)}"


async def _margin_issues(db: AsyncSession, product: Product, active_rules: list[PricingRule]) -> list[str]:
    """What the diagnosis says of the merchant's minimum margin: which maximum prices are too low for
    it, or that the product's price can only go up."""
    min_margin = await SettingsService(db).min_margin_percent(product.user_id)
    floor = margin_floor(product, min_margin)
    if floor is None:
        return []
    maxima = [(f"Rule '{rule.name}'", rule.max_price or product.max_price) for rule in active_rules]
    conflicts = [
        f"MARGIN_ABOVE_MAX_PRICE: {what} gives no recommendation. {conflict}"
        for what, maximum in [*maxima, ("A competitor's price alone", product.max_price)]
        if (conflict := margin_conflict(product, maximum, min_margin))
    ]
    if not conflicts and product.current_price and product.current_price <= floor:
        return [
            f"PRICE_AT_MARGIN_FLOOR: Your price of {product.current_price} is not above "
            f"{margin_floor_text(product, min_margin)}, so only a higher price is recommended"
        ]
    return conflicts


@router.get("/recommendations/diagnose/{product_id}")
async def diagnose_product_recommendations(
    request: Request,
    product_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Diagnose why recommendations aren't being generated for a product. Nothing is stored: "recommendations"
    holds what a generation would recommend now, as a preview without an id.

    Returns detailed information about:
    - Product status
    - Linked competitors and their prices
    - Active pricing rules
    - Current market signals
    - Why rules aren't matching
    """
    # Get product
    product = await db.get(Product, product_id)
    if not product or product.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Product not found")

    stored_price = product.current_price
    product = await PriceSyncService(db).as_in_the_store(product, current_user.id)

    diagnosis = {
        "product": {
            "id": str(product.id),
            "name": product.name,
            "current_price": str(stored_price),
            "auto_pricing_enabled": product.auto_pricing_enabled,
            "min_price": str(product.min_price) if product.min_price else None,
            "max_price": str(product.max_price) if product.max_price else None,
        },
        "competitors": [],
        "rules": [],
        "signals": {},
        "issues": [],
        "recommendations": [],
    }

    if product.current_price != stored_price:
        diagnosis["issues"].append(
            f"STORE_PRICE_DIFFERS: Your store shows {product.current_price} and ActualPrice {stored_price}. The next "
            "run takes over the store's price, and this diagnosis goes by it"
        )

    # Check competitor products linked to this product
    stmt = (
        select(CompetitorProduct, Competitor)
        .join(Competitor, CompetitorProduct.competitor_id == Competitor.id)
        .where(CompetitorProduct.product_id == product_id)
        .where(CompetitorProduct.is_active)
    )
    result = await db.execute(stmt)
    competitor_products = result.all()

    if not competitor_products:
        diagnosis["issues"].append("NO_COMPETITOR_PRODUCTS: No competitor products linked to this product")

    own_currency = (await product_currencies(db, [product_id])).get(product_id)
    # As the engine counts prices (SignalProcessor._get_competitor_prices): entries of one name are one competitor
    on_sale = {
        competitor.name.lower().strip()
        for cp, competitor in competitor_products
        if cp.current_price
        and cp.price_available
        and not cp.price_too_old
        and can_be_compared(cp.currency, own_currency)
    }
    for cp, competitor in competitor_products:
        diagnosis["competitors"].append(
            {
                "competitor_id": str(competitor.id),
                "competitor_name": competitor.name,
                "competitor_product_name": cp.competitor_product_name,
                "current_price": str(cp.current_price) if cp.current_price else None,
                # False: its price counts only when the competitor has no available page with one
                "price_available": cp.price_available,
                "last_price_update": cp.last_price_update.isoformat() if cp.last_price_update else None,
                "last_checked_at": cp.last_checked_at.isoformat() if cp.last_checked_at else None,
                "last_check_error": cp.last_check_error,
            }
        )

        if not cp.current_price:
            diagnosis["issues"].append(f"NO_COMPETITOR_PRICE: Competitor '{competitor.name}' has no price set")
        elif not can_be_compared(cp.currency, own_currency):
            diagnosis["issues"].append(
                f"COMPETITOR_PRICE_IN_ANOTHER_CURRENCY: Competitor '{competitor.name}' sells in {cp.currency} and your "
                f"store in {own_currency}, so this price is not used"
            )
        elif cp.price_too_old:
            diagnosis["issues"].append(
                f"COMPETITOR_PRICE_TOO_OLD: The price of competitor '{competitor.name}' was not read again for more "
                f"than {PRICE_LASTS.days} days, so it is not used"
            )
        elif not cp.price_available and competitor.name.lower().strip() in on_sale:
            diagnosis["issues"].append(
                f"COMPETITOR_PAGE_SOLD_OUT: '{cp.competitor_product_name}' was not available at '{competitor.name}' when "
                "its page was last read. Its price is not used while another page of this competitor offers the product"
            )

    # Check pricing rules for this product: the merchant's rules, inactive ones too, that apply to it
    stmt = select(PricingRule).where(PricingRule.user_id == current_user.id)
    result = await db.execute(stmt)
    rules = [rule for rule in result.scalars().all() if rule.applies_to_product(product.id, product.category)]

    if not rules:
        diagnosis["issues"].append(
            "NO_RULES: No pricing rules configured for this product. "
            "Competitor-based recommendations can still be generated if competitor products are linked."
        )

    active_rules = [r for r in rules if r.is_active]
    if rules and not active_rules:
        diagnosis["issues"].append("NO_ACTIVE_RULES: Rules exist but none are active")

    evaluator = RuleEvaluator(db)
    waiting = await evaluator.cooldown_ends(rules, product.id)
    for rule in rules:
        rule_info = {
            "id": str(rule.id),
            "name": rule.name,
            "rule_type": rule.rule_type.value if hasattr(rule.rule_type, "value") else rule.rule_type,
            "is_active": rule.is_active,
            "priority": rule.priority,
            "action": rule.action.value if hasattr(rule.action, "value") else rule.action,
            "action_value": str(in_force(rule)["action_value"]),
            "cooldown_hours": rule.cooldown_hours,
            "last_triggered_at": rule.last_triggered_at.isoformat() if rule.last_triggered_at else None,
        }

        # Check if rule is in cooldown for this product
        if rule.id in waiting:
            cooldown_until = waiting[rule.id].isoformat()
            rule_info["in_cooldown"] = True
            rule_info["cooldown_until"] = cooldown_until
            diagnosis["issues"].append(
                f"RULE_COOLDOWN: Rule '{rule.name}' is in cooldown for this product until {cooldown_until}"
            )

        # Check that the rule's competitor, when it names one, is linked to the product
        rule_type_value = rule.rule_type.value if hasattr(rule.rule_type, "value") else rule.rule_type
        if rule_type_value == "competitor_relative":
            rule_info["competitor_id"] = str(rule.competitor_id) if rule.competitor_id else None
            if rule.competitor_id:
                # As the engine finds it: by its id, else a linked entry of the same name (any price will do here).
                linked = dict.fromkeys((cp.competitor_id for cp, _ in competitor_products), Decimal(1))
                if rule.competitor_id not in linked and not await evaluator._match_competitor_by_name(
                    rule.competitor_id, linked
                ):
                    diagnosis["issues"].append(
                        f"COMPETITOR_NOT_LINKED: Rule '{rule.name}' references competitor "
                        f"{rule.competitor_id} but no CompetitorProduct links that competitor to this product"
                    )
        elif rule_type_value == "viral_detection" and rule.is_active and rule.viral_threshold_reach:
            diagnosis["issues"].append(
                f"RULE_WAITS_FOR_REACH: Rule '{rule.name}' asks for a reach, which Reddit does not tell, so it never "
                "acts. Give it a number of votes and comments instead"
            )

        diagnosis["rules"].append(rule_info)

    diagnosis["issues"] += await _margin_issues(db, product, active_rules)

    # Gather current signals
    signals = None
    try:
        signal_processor = SignalProcessor(db)
        signals = await signal_processor.gather_signals(product)

        diagnosis["signals"] = {
            "sentiment_score": None if signals.sentiment_score is None else float(signals.sentiment_score),
            "sentiment_change_24h": (
                None if signals.sentiment_change_24h is None else float(signals.sentiment_change_24h)
            ),
            "mention_count_24h": signals.mention_count_24h,
            "mention_baseline": signals.mention_baseline,
            "viral_detected": signals.viral_detected,
            "viral_reach": signals.viral_reach,
            "viral_engagement": signals.viral_engagement,
            "viral_sentiment": None if signals.viral_sentiment is None else float(signals.viral_sentiment),
            "competitor_prices": {str(k): float(v) for k, v in signals.competitor_prices.items()},
            "is_trending": signals.is_trending,
            "trend_direction": signals.trend_direction,
        }

        if not signals.competitor_prices:
            diagnosis["issues"].append(
                "NO_COMPETITOR_SIGNALS: No competitor prices found in signals. "
                "Check that CompetitorProduct records have current_price set."
            )
    except Exception:
        logger.exception(f"Diagnose: gathering the signals of product {product_id} failed")
        diagnosis["signals"] = {"error": _SIGNALS_FAILED}
        diagnosis["issues"].append("SIGNAL_ERROR: Could not gather the market signals for this product.")

    for rule in active_rules if signals is not None else []:
        try:
            match_details = await evaluator._evaluate_rule(rule, product, signals)
            if match_details and gives_no_price(product, rule, signals, match_details):
                diagnosis["issues"].append(
                    f"RULE_GIVES_NO_PRICE: Rule '{rule.name}' matches, but its action gives no price, "
                    "so it is passed over"
                )
            if rule.rule_type != RuleType.COMPETITOR_RELATIVE:
                continue
            details = await evaluator._eval_competitor_relative(rule, signals)
            if details and not evaluator._in_price_position(rule, product, details):
                position = _POSITION_TEXT.get(details["price_position"], details["price_position"])
                diagnosis["issues"].append(
                    f"PRICE_POSITION: Rule '{rule.name}' acts only while your price is {position} the competitor's. "
                    f"Yours is {product.current_price}, the competitor's {details['competitor_price']:.2f}"
                )
        except Exception as e:
            logger.error(f"Diagnose: rule {rule.id} could not be checked for product {product_id}: {type(e).__name__}")
            diagnosis["issues"].append(f"RULE_ERROR: Rule '{rule.name}' could not be checked")

    service = RecommendationService(db)
    waiting_issues, is_pending = await _waiting_issues(service, product)
    diagnosis["issues"] += waiting_issues

    # What a generation would recommend now, or why nothing
    try:
        recommendation = await service.preview_recommendation(product, current_user.id)

        if recommendation:
            diagnosis["recommendations"].append(
                {
                    "id": None,
                    "current_price": str(recommendation.current_price),
                    "recommended_price": str(recommendation.recommended_price),
                    "change_percent": str(recommendation.change_percent),
                    "confidence_score": str(recommendation.confidence_score),
                    "status": "preview",
                    "data_source": recommendation.factors.get("data_source", "rule_based")
                    if recommendation.factors
                    else "rule_based",
                }
            )
        else:
            why = await _why_nothing(service, product, signals or MarketSignals())
            diagnosis["issues"].append(f"NO_RECOMMENDATION_GENERATED: {why}")
    except Exception:
        logger.exception(f"Diagnose: generating a recommendation for product {product_id} failed")
        diagnosis["issues"].append(f"GENERATION_ERROR: {_GENERATION_FAILED}")

    # Summary
    diagnosis["summary"] = {
        "has_competitors": len(diagnosis["competitors"]) > 0,
        "has_active_rules": len([r for r in diagnosis["rules"] if r.get("is_active")]) > 0,
        "has_competitor_prices": bool(diagnosis["signals"].get("competitor_prices")),
        "issue_count": len(diagnosis["issues"]),
        "can_generate": bool(diagnosis["recommendations"]) and not is_pending,
    }

    return diagnosis


@router.post("/recommendations/generate/{product_id}", response_model=PriceRecommendationResponse | None)
@limiter.limit(ANALYSIS_RATE_LIMIT)
async def generate_recommendation(
    request: Request,
    product_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Manually trigger recommendation generation for a product."""
    product = await db.get(Product, product_id)
    if not product or product.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Product not found")

    service = RecommendationService(db)
    recommendation = await service.generate_recommendation(product, current_user.id, requested_by_merchant=True)
    return recommendation


@router.post("/recommendations/generate-all")
@limiter.limit(ANALYSIS_RATE_LIMIT)
async def generate_all_recommendations(
    request: Request,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Generate recommendations for all eligible products.

    Eligible products:
    - Products an active pricing rule applies to (a rule for one product, a list of products,
      categories or all products), OR
    - Products with linked competitor products (for competitor fallback)

    This enables:
    - Rule-based recommendations for products with explicit pricing rules
    - Competitor-based fallback recommendations for products with only competitor data

    FIX (2026-01-27): Now includes products with competitor links, not just
    products with active rules. This enables WooCommerce products (and any
    products without explicit rules) to get competitor-based recommendations.

    Previous behavior: Only products with active pricing rules were processed,
    which excluded WooCommerce products that had competitors linked but no rules.

    FIX (2026-12-10): a failed auto-apply inside generate_recommendation rolls the
    session back, which expires every instance loaded in it: current_user and all the
    products below. Reading them afterwards raised MissingGreenlet (product.id in the
    except branch), and the route answered 500. The user id and each product's id and
    name are now read first; generate_recommendation reloads the product it is given,
    and after an error the session is rolled back so that the next product can go on.

    FIX (2026-12-23): each result with a recommendation has its "status" once an automatic apply
    is over: "applied" when the product's price was changed at once, "pending" when it waits for
    the merchant. "recommendations_applied" counts the applied ones.

    FIX (2026-12-29, BUG-1041): the request went through the whole catalogue before it answered, with
    a read from the store for each product. More than 25 products are queued now, as a run the merchant
    asked for (services/pricing/generation_runs.py), and so are fewer while a job is at work on them.
    The answer comes at once: "queued" is true, "products_queued" says how many, and the counts are 0.
    While a run they asked for goes on, the same answer and no second one. 503 when nothing could be
    queued.
    """
    user_id = current_user.id

    # As the hourly run chooses (workers/tasks/pricing_tasks.py), and also the products with only a
    # competitor's price.
    product_ids = await generation_runs.products_covered(db, user_id, with_competitor_prices=True)
    await db.commit()  # no connection is kept while Redis answers

    if not product_ids:
        return {
            "message": "No eligible products found. Products need either active pricing rules or linked competitor products with prices.",
            "products_checked": 0,
            "recommendations_created": 0,
            "recommendations_applied": 0,
            "recommendations_by_source": {"rule_based": 0, "competitor_only": 0},
            "results": [],
        }

    run_id = uuid4().hex
    if len(product_ids) > _IN_THE_REQUEST or not await generation_runs.begin_in_request(user_id, run_id):
        try:
            await generation_runs.start_own_run(user_id, run_id)
        except generation_runs.RunNotQueuedError:
            raise HTTPException(status_code=503, detail=generation_runs.RUN_NOT_QUEUED_MESSAGE) from None
        return {
            "message": f"Products worked on in the background: {len(product_ids)}. New recommendations appear on the pricing page.",
            "products_checked": 0,
            "recommendations_created": 0,
            "recommendations_applied": 0,
            "recommendations_by_source": {"rule_based": 0, "competitor_only": 0},
            "results": [],
            "queued": True,
            "products_queued": len(product_ids),
        }

    try:
        return await generate_recommendations_now(db, user_id, product_ids, run_id)
    finally:
        await generation_runs.give_back(generation_runs.AT_WORK, user_id, run_id)
        await generation_runs.give_back(generation_runs.ASKED, user_id, run_id)


async def generate_recommendations_now(db: AsyncSession, user_id: UUID, product_ids: list[UUID], run_id: str) -> dict:
    """generate-all while the merchant waits: one product after the other, and what became of each."""
    found = await db.execute(select(Product).where(Product.id.in_(product_ids)))
    product_of = {product.id: product for product in found.scalars().all()}
    products = [(product_of[id_], id_, product_of[id_].name) for id_ in product_ids if id_ in product_of]

    results = []
    recommendations_created = 0
    recommendations_applied = 0
    rule_based_count = 0
    competitor_only_count = 0

    service = RecommendationService(db)
    marked_at = monotonic()

    for product, product_id, product_name in products:
        if monotonic() - marked_at > _MARKS_RENEWED_AFTER:
            await generation_runs.begin_in_request(user_id, run_id)
            marked_at = monotonic()
        try:
            recommendation = await service.generate_recommendation(product, user_id, requested_by_merchant=True)

            if recommendation:
                recommendations_created += 1

                # Determine data source from factors
                factors = recommendation.factors or {}
                data_source = factors.get("data_source", "rule_based")

                if data_source == "competitor_only":
                    competitor_only_count += 1
                else:
                    rule_based_count += 1

                if recommendation.status == RecommendationStatus.APPLIED:
                    recommendations_applied += 1

                results.append(
                    {
                        "product_id": str(product_id),
                        "product_name": product_name,
                        "success": True,
                        "recommendation_id": str(recommendation.id),
                        "current_price": str(product.current_price),
                        "recommended_price": str(recommendation.recommended_price),
                        "change_percent": str(recommendation.change_percent),
                        "confidence_score": str(recommendation.confidence_score),
                        "data_source": data_source,
                        "requires_approval": recommendation.requires_approval,
                        "status": str(recommendation.status),
                    }
                )
            else:
                results.append(
                    {
                        "product_id": str(product_id),
                        "product_name": product_name,
                        "success": True,
                        "recommendation_id": None,
                        "message": "No rule gave a price and no competitor fallback applicable, or price unchanged",
                    }
                )
        except Exception:
            # The exception's text can carry SQL and its parameters: logged, not returned.
            logger.exception(f"Error generating recommendation for product {product_id}")
            # Whatever failed may have left the transaction to be rolled back; without this
            # every later product failed too.
            with contextlib.suppress(Exception):
                await db.rollback()
            results.append(
                {
                    "product_id": str(product_id),
                    "product_name": product_name,
                    "success": False,
                    "error": _GENERATION_FAILED,
                }
            )

    return {
        "message": f"Processed {len(products)} products, created {recommendations_created} recommendations",
        "products_checked": len(products),
        "recommendations_created": recommendations_created,
        "recommendations_applied": recommendations_applied,
        "recommendations_by_source": {"rule_based": rule_based_count, "competitor_only": competitor_only_count},
        "results": results,
    }
