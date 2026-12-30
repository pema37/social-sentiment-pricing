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
CompetitorProduct.last_checked_at, which the model does not have. "last_checked_at" in its answer
is last_price_update, the time the scraper stored the price.

FIX (2026-12-23, review F6, BUG-971): generate-all's answer says which recommendations were applied
at once: "status" in each result with a recommendation, and "recommendations_applied".

FIX (2026-12-24): diagnose names a rule's cooldown for this product (RuleEvaluator.cooldown_ends)
and the price position that holds a competitor rule back, and no longer calls a competitor rule
without a competitor faulty: it goes by the lowest price. It names a rule that matches and is passed
over, because its action gives no price, and one that it cannot check (2026-12-29).
"""

import contextlib
import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.rate_limit import ANALYSIS_RATE_LIMIT, limiter
from db.session import get_session
from models.competitor import Competitor
from models.competitor_product import CompetitorProduct
from models.price_recommendation import RecommendationStatus
from models.pricing_rule import PricingRule, RuleType
from models.product import Product
from models.user import User
from schemas.pricing import PriceRecommendationResponse
from services.integration.store_currency import can_be_compared, product_currencies
from services.pricing.recommendation_helpers import gives_no_price
from services.pricing.recommendation_service import RecommendationService
from services.pricing.rule_evaluator import RuleEvaluator, in_force
from services.pricing.signal_processor import SignalProcessor

router = APIRouter()
logger = logging.getLogger(__name__)

# What the answers say when a step failed: the exception itself is logged, never returned.
_SIGNALS_FAILED = "Could not gather the market signals."
_GENERATION_FAILED = "Could not generate a recommendation for this product."

# How the diagnosis puts a rule's price position.
_POSITION_TEXT = {"below": "below", "match": "about the same as", "above": "above"}


@router.get("/recommendations/diagnose/{product_id}")
async def diagnose_product_recommendations(
    request: Request,
    product_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Diagnose why recommendations aren't being generated for a product.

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

    diagnosis = {
        "product": {
            "id": str(product.id),
            "name": product.name,
            "current_price": str(product.current_price),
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
    for cp, competitor in competitor_products:
        diagnosis["competitors"].append(
            {
                "competitor_id": str(competitor.id),
                "competitor_name": competitor.name,
                "competitor_product_name": cp.competitor_product_name,
                "current_price": str(cp.current_price) if cp.current_price else None,
                "last_checked_at": cp.last_price_update.isoformat() if cp.last_price_update else None,
            }
        )

        if not cp.current_price:
            diagnosis["issues"].append(f"NO_COMPETITOR_PRICE: Competitor '{competitor.name}' has no price set")
        elif not can_be_compared(cp.currency, own_currency):
            diagnosis["issues"].append(
                f"COMPETITOR_PRICE_IN_ANOTHER_CURRENCY: Competitor '{competitor.name}' sells in {cp.currency} and your "
                f"store in {own_currency}, so this price is not used"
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
                competitor_ids = [str(cp.competitor_id) for cp, _ in competitor_products]
                if str(rule.competitor_id) not in competitor_ids:
                    diagnosis["issues"].append(
                        f"COMPETITOR_NOT_LINKED: Rule '{rule.name}' references competitor "
                        f"{rule.competitor_id} but no CompetitorProduct links that competitor to this product"
                    )

        diagnosis["rules"].append(rule_info)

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

    # Try to generate recommendation and capture why it fails
    try:
        service = RecommendationService(db)
        # A GET: it changes no price. What it stores is a pending recommendation like any other.
        recommendation = await service.generate_recommendation(
            product, current_user.id, requested_by_merchant=True, apply_automatically=False
        )

        if recommendation:
            diagnosis["recommendations"].append(
                {
                    "id": str(recommendation.id),
                    "current_price": str(recommendation.current_price),
                    "recommended_price": str(recommendation.recommended_price),
                    "change_percent": str(recommendation.change_percent),
                    "confidence_score": str(recommendation.confidence_score),
                    "status": recommendation.status.value
                    if hasattr(recommendation.status, "value")
                    else recommendation.status,
                    "data_source": recommendation.factors.get("data_source", "rule_based")
                    if recommendation.factors
                    else "rule_based",
                }
            )
        else:
            diagnosis["issues"].append(
                "NO_RECOMMENDATION_GENERATED: RecommendationService returned None. "
                "This means no rule gave a price, no competitor fallback was possible, "
                "or the calculated price equals current price."
            )
    except Exception:
        logger.exception(f"Diagnose: generating a recommendation for product {product_id} failed")
        diagnosis["issues"].append(f"GENERATION_ERROR: {_GENERATION_FAILED}")

    # Summary
    diagnosis["summary"] = {
        "has_competitors": len(diagnosis["competitors"]) > 0,
        "has_active_rules": len([r for r in diagnosis["rules"] if r.get("is_active")]) > 0,
        "has_competitor_prices": bool(diagnosis["signals"].get("competitor_prices")),
        "issue_count": len(diagnosis["issues"]),
        "can_generate": len(diagnosis["issues"]) == 0 or len(diagnosis["recommendations"]) > 0,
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
    """
    user_id = current_user.id

    # ═══════════════════════════════════════════════════════════════════════
    # FIX (2026-01-27): Include products with EITHER active rules OR competitor products
    # Previously: Only products with active rules (inner join excluded products without rules)
    # Now: Products with rules OR products with competitor products are included
    # ═══════════════════════════════════════════════════════════════════════

    # The merchant's active rules, loaded once: which products a rule applies to is asked of the
    # rule (applies_to_product), as the hourly task does.
    rules_result = await db.execute(
        select(PricingRule).where(PricingRule.user_id == user_id).where(PricingRule.is_active)
    )
    active_rules = rules_result.scalars().all()
    # These only choose the products. Each generation below reads the rules again, and one still in
    # the session would come back as it is now, whatever the merchant changes in the meantime.
    for rule in active_rules:
        db.expunge(rule)

    # Subquery: products with active competitor products that have prices
    has_competitor_products = (
        select(CompetitorProduct.product_id)
        .where(CompetitorProduct.is_active)
        .where(CompetitorProduct.current_price.isnot(None))
    )

    # The merchant's active products, each with whether it has such a competitor product
    stmt = (
        select(Product, Product.id.in_(has_competitor_products))
        .where(Product.user_id == user_id)
        .where(Product.is_active)
    )

    # Keep the products that match EITHER condition
    result = await db.execute(stmt)
    products = [
        (product, product.id, product.name)
        for product, has_competitor_price in result.all()
        if has_competitor_price or any(rule.applies_to_product(product.id, product.category) for rule in active_rules)
    ]

    if not products:
        return {
            "message": "No eligible products found. Products need either active pricing rules or linked competitor products with prices.",
            "products_checked": 0,
            "recommendations_created": 0,
            "recommendations_applied": 0,
            "recommendations_by_source": {"rule_based": 0, "competitor_only": 0},
            "results": [],
        }

    results = []
    recommendations_created = 0
    recommendations_applied = 0
    rule_based_count = 0
    competitor_only_count = 0

    service = RecommendationService(db)

    for product, product_id, product_name in products:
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
