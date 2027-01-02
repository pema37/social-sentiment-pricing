# backend/api/v1/routes/pricing/simulation.py
"""
Rule testing and pricing simulation endpoints.

FIX (2026-12-23, BUG-924): both answered 500 for every rule. They called the async
RuleEvaluator._evaluate_rule without await, so every rule seemed to match, and then two methods
that RecommendationService does not have. They show what a generation would recommend by the rule
now (_recommended_price); nothing is stored, pushed to a store or recorded. The simulation also
counts the rules for the product's category, and its best recommendation is the one of the first
rule that matches and gives a price, as in a generation.

FIX (2026-12-30): testing a rule without a product of its own (a rule for all products, a list or
categories) answered 404. It is tested on the first product it applies to (_product_to_test).
"""

import contextlib
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.rate_limit import ANALYSIS_RATE_LIMIT, limiter
from db.session import get_session
from models.pricing_rule import PricingRule
from models.product import Product
from models.user import User
from schemas.pricing import (
    RuleTestRequest,
    RuleTestResponse,
    SimulationRequest,
    SimulationResponse,
)
from services.integration.store_currency import product_currencies
from services.price_text import amount_text
from services.pricing.recommendation_helpers import (
    BoundaryEnforcer,
    PriceCalculator,
    gives_no_price,
    is_new_price,
    margin_conflict,
)
from services.pricing.rule_evaluator import MarketSignals, RuleEvaluator
from services.pricing.settings_service import SettingsService
from services.pricing.signal_processor import SignalProcessor

router = APIRouter()

# The reason given for a rule that matches and has no price in the answer.
_NO_NEW_PRICE = "The rule matches, but gives no new price: nothing would be recommended"
# The same in a simulation, where something else can decide instead.
_PASSED_OVER = (
    "The rule matches, but its action gives no price: it is passed over; "
    "without another rule the lowest competitor price decides"
)
_NOTHING_TO_TEST_ON = "This rule applies to none of your products, so there is nothing to test it on"


def _no_new_price(product: Product, rule: PricingRule, min_margin_percent: Decimal) -> str:
    """The reason given then, with the maximum price that is too low for the merchant's margin."""
    conflict = margin_conflict(product, rule.max_price or product.max_price, min_margin_percent)
    return f"{_NO_NEW_PRICE}. {conflict}" if conflict else _NO_NEW_PRICE


def _recommended_price(
    product: Product,
    rule: PricingRule,
    signals: MarketSignals,
    match_details: dict,
    min_margin_percent: Decimal | None = None,
) -> tuple[Decimal | None, Decimal | None]:
    """
    The price a generation would recommend for the product by `rule`, which matches, and its change
    in percent. (None, None) when it would recommend nothing: the rule's action gives no price (a
    competitor's price, without that competitor), the price is the product's own or 0.00, also after
    the bounds, or the product has no price to change.

    As RecommendationService._create_rule_based_recommendation computes it: the rule's price, then
    its maximum change and the price bounds, which win (the rule's own, else the product's), the
    merchant's minimum margin among them.
    """
    if not product.current_price or gives_no_price(product, rule, signals, match_details):
        return None, None
    price = PriceCalculator.calculate_new_price(product, rule, signals, match_details)
    if price == product.current_price:
        return None, None
    price = BoundaryEnforcer.apply_boundaries(price, product, rule, min_margin_percent)
    if not is_new_price(price, product):
        return None, None
    return price, BoundaryEnforcer.calculate_change_percent(product.current_price, price)


async def _product_to_test(db: AsyncSession, rule: PricingRule) -> Product | None:
    """
    The rule's own product, else the first one that the rule applies to: the active ones first (a run
    generates for no others), by name, then by id.
    """
    product_id = rule.product_id
    if not product_id:
        products = await db.execute(
            select(Product.id, Product.category)
            .where(Product.user_id == rule.user_id)
            .order_by(Product.is_active.desc(), Product.name, Product.id)
        )
        covered = (found for found, category in products.all() if rule.applies_to_product(found, category))
        product_id = next(covered, None)
    return await db.get(Product, product_id) if product_id else None


def _build_signals_from_mock(mock) -> MarketSignals:
    """Build MarketSignals from mock data."""
    competitor_prices = {}
    if mock.competitor_prices:
        for k, v in mock.competitor_prices.items():
            with contextlib.suppress(ValueError):
                competitor_prices[UUID(k)] = v

    return MarketSignals(
        sentiment_score=mock.sentiment_score,
        sentiment_change_24h=mock.sentiment_change_24h,
        mention_count_24h=mock.mention_count_24h or 0,
        mention_baseline=mock.mention_baseline or 0,
        viral_detected=mock.viral_detected or False,
        viral_reach=mock.viral_reach or 0,
        viral_engagement=mock.viral_engagement or 0,
        viral_sentiment=mock.viral_sentiment,
        competitor_prices=competitor_prices,
    )


async def _signals(db: AsyncSession, product: Product, mock) -> MarketSignals:
    """The signals the rules are tried on: those of the request, else the product's own."""
    if not mock:
        return await SignalProcessor(db).gather_signals(product)
    signals = _build_signals_from_mock(mock)
    signals.currency = (await product_currencies(db, [product.id])).get(product.id)
    return signals


def _signals_to_dict(signals: MarketSignals) -> dict:
    """Convert MarketSignals to dict for response."""
    return {
        "sentiment_score": float(signals.sentiment_score) if signals.sentiment_score is not None else None,
        "sentiment_change_24h": float(signals.sentiment_change_24h)
        if signals.sentiment_change_24h is not None
        else None,
        "mention_count_24h": signals.mention_count_24h,
        "mention_baseline": signals.mention_baseline,
        "viral_detected": signals.viral_detected,
        "viral_reach": signals.viral_reach,
        "viral_engagement": signals.viral_engagement,
        "viral_sentiment": float(signals.viral_sentiment) if signals.viral_sentiment is not None else None,
        "competitor_prices": {str(k): float(v) for k, v in signals.competitor_prices.items()},
    }


@router.post("/rules/{rule_id}/test", response_model=RuleTestResponse)
@limiter.limit(ANALYSIS_RATE_LIMIT)
async def test_rule(
    request: Request,
    rule_id: UUID,
    data: RuleTestRequest = None,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Test a pricing rule without creating a recommendation.

    Whether the rule matches the signals, and the price a generation would then recommend for the
    rule's product. The rule's cooldown is not looked at, nor whether the rule is active.

    A rule without a product of its own is tested on the first product it applies to: the active ones
    first, by name. The answer names the product. 404 when the rule applies to none.
    """
    rule = await db.get(PricingRule, rule_id)
    if not rule or rule.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Rule not found")

    product = await _product_to_test(db, rule)
    if not product and not rule.product_id:
        raise HTTPException(status_code=404, detail=_NOTHING_TO_TEST_ON)
    if not product or product.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Product not found")

    signals = await _signals(db, product, data and data.mock_signals)

    # Evaluate rule
    rule_evaluator = RuleEvaluator(db)
    match_details = await rule_evaluator._evaluate_rule(rule, product, signals)

    # Calculate price
    calculated_price = None
    change_percent = None

    if match_details:
        min_margin = await SettingsService(db).min_margin_percent(current_user.id)
        calculated_price, change_percent = _recommended_price(product, rule, signals, match_details, min_margin)
        if calculated_price is None:
            reason = _no_new_price(product, rule, min_margin)
        else:
            now, then = (amount_text(price, signals.currency) for price in (product.current_price, calculated_price))
            reason = f"Rule would change price from {now} to {then} ({change_percent:+.2f}%)"
    else:
        reason = "Rule conditions not met"

    return RuleTestResponse(
        rule_id=rule.id,
        rule_name=rule.name,
        product_id=product.id,
        product_name=product.name,
        would_trigger=match_details is not None,
        match_details=match_details,
        signals_used=_signals_to_dict(signals),
        calculated_price=calculated_price,
        change_percent=change_percent,
        reason=reason,
    )


@router.post("/simulate", response_model=SimulationResponse)
@limiter.limit(ANALYSIS_RATE_LIMIT)
async def simulate_pricing(
    request: Request,
    data: SimulationRequest,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Simulate pricing for a product - evaluate all rules without creating recommendations.

    The merchant's active rules that apply to the product, by priority, each with whether it matches
    and the price a generation would then recommend. The rules' cooldowns are not looked at. A
    generation without a rule that gives a price can still follow the lowest competitor price: the
    reason of a rule that is passed over says so, the price is not shown.
    """
    product = await db.get(Product, data.product_id)
    if not product or product.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Product not found")

    signals = await _signals(db, product, data.mock_signals)

    # Get all active rules
    rule_evaluator = RuleEvaluator(db)
    all_rules = await rule_evaluator.get_active_rules(product.id, current_user.id, product.category)

    min_margin = await SettingsService(db).min_margin_percent(current_user.id)
    triggered_rules = []
    signals_dict = _signals_to_dict(signals)

    for rule in all_rules:
        match_details = await rule_evaluator._evaluate_rule(rule, product, signals)

        calculated_price = None
        change_percent = None

        if match_details:
            calculated_price, change_percent = _recommended_price(product, rule, signals, match_details, min_margin)
            if calculated_price is not None:
                then = amount_text(calculated_price, signals.currency)
                reason = f"Would change price to {then} ({change_percent:+.2f}%)"
            elif gives_no_price(product, rule, signals, match_details):
                reason = _PASSED_OVER
            else:
                reason = _no_new_price(product, rule, min_margin)
        else:
            reason = "Conditions not met"

        triggered_rules.append(
            RuleTestResponse(
                rule_id=rule.id,
                rule_name=rule.name,
                product_id=product.id,
                product_name=product.name,
                would_trigger=match_details is not None,
                match_details=match_details,
                signals_used=signals_dict,
                calculated_price=calculated_price,
                change_percent=change_percent,
                reason=reason,
            )
        )

    # Best recommendation (highest priority triggered rule). A generation takes the first rule that
    # matches and is not passed over, and tries no other when it gives the price the product has.
    best_recommendation = None
    first = next((tr for tr in triggered_rules if tr.would_trigger and tr.reason != _PASSED_OVER), None)
    if first is not None and first.calculated_price is not None and first.change_percent is not None:
        best_recommendation = {
            "rule_id": str(first.rule_id),
            "rule_name": first.rule_name,
            "recommended_price": float(first.calculated_price),
            "change_percent": float(first.change_percent),
        }

    return SimulationResponse(
        product_id=product.id,
        product_name=product.name,
        current_price=product.current_price,
        rules_evaluated=len(all_rules),
        rules_triggered=sum(1 for tr in triggered_rules if tr.would_trigger),
        triggered_rules=triggered_rules,
        best_recommendation=best_recommendation,
    )
