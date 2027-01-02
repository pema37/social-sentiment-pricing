# backend/services/pricing/competitor_fallback.py
"""
Competitor Fallback Service - Generates recommendations based on competitor price alone.

Used when no pricing rule matches and gives a price (e.g., insufficient sentiment data).
Provides basic price recommendations based on competitive positioning.

FIX (2026-01-24): Now respects user's auto-approval settings.
FIX (2026-02-18): Wired PipelineAdapter to produce typed ScoutOutput,
AnalystOutput, StrategistOutput evidence chains — same pattern as
recommendation_service.py, with rule=None. Evidence is stored in
factors dict → extracted by record_merchant_decision() → stored as
JSONB on RecommendationOutcome for calibration & backward learning.
FIX (2026-12-16) BUG-325: the fallback's confidence follows CONFIDENCE_HISTORY_MODE, as the rule
path's does. It is evaluated on the session (ConfidenceCalculator.evaluate for a recommendation
without a rule: the product's price history recorded under the merchant and its sentiment, read in
a SAVEPOINT; rule confidence and historical accuracy are neutral). Shadow mode: the confidence in
force is the fixed COMPETITOR_CONFIDENCE, with the breakdown and the evidence chain of before,
and the session-backed one is stored beside it in factors["confidence_shadow"]. Live mode: the
session-backed one is the confidence, with its breakdown. In both modes a highly volatile market
sends the change to the merchant, as on the rule path: requires_approval and
factors["manual_review_required"].
FIX (2026-12-23, cross): an automatic apply that the daily limit holds back is no failed one in
the log, and an error met on the way is logged by its type only, as on the rule path.
FIX (2026-12-29, BUG-520): the merchant's minimum margin bounds the price, as on the rule path.
"""

import logging
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_settings import PricingSettings
from models.product import Product
from services.price_text import amount_text

from .confidence_calculator import LIVE_MODE, ConfidenceCalculator, ConfidenceResult
from .pipeline_adapter import PipelineAdapter
from .recommendation_helpers import BoundaryEnforcer, add_manual_review_reason
from .rule_evaluator import MarketSignals
from .settings_service import SettingsService
from .total_change import total_change_flag

logger = logging.getLogger(__name__)


# Thresholds for competitor-based pricing decisions
ABOVE_COMPETITOR_THRESHOLD = Decimal("10")  # We're >10% above = suggest decrease
BELOW_COMPETITOR_THRESHOLD = Decimal("-15")  # We're >15% below = suggest increase
MAX_VALID_COMPETITOR_PRICE = Decimal("5000")  # Filter out scraping errors
COMPETITOR_MATCH_FACTOR = Decimal("0.98")  # Match at 98% of competitor
INCREASE_FACTOR = Decimal("1.05")  # 5% increase when below competitor
MIN_CHANGE_THRESHOLD = Decimal("1")  # Skip changes <1%
COMPETITOR_CONFIDENCE = Decimal("0.65")  # Lower confidence for competitor-only


class CompetitorFallbackService:
    """Generates recommendations based on competitor pricing."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.settings_service = SettingsService(db)

    async def generate(
        self,
        product: Product,
        user_id: UUID,
        signals: MarketSignals,
        *,
        apply_automatically: bool = True,
        preview: bool = False,
    ) -> PriceRecommendation | None:
        """
        Generate a recommendation based on competitor price alone. apply_automatically: False leaves
        it pending, whatever the merchant's settings. preview: it is returned, not stored.

        Returns:
            PriceRecommendation with data_source='competitor_only', or None
        """
        # Find valid competitor price
        competitor_price, competitor_id = self._find_valid_competitor_price(signals.competitor_prices)

        if not competitor_price:
            logger.debug(f"No valid competitor prices for product {product.id}")
            return None

        # Validate current price
        if not self._is_valid_current_price(product):
            return None

        # Calculate recommendation
        new_price, reasoning = self._calculate_competitor_based_price(product, competitor_price, signals.currency)

        if new_price is None:
            return None

        # Apply constraints and validate
        read_settings = self.settings_service.for_reading if preview else self.settings_service.get_or_create
        settings = await read_settings(user_id)
        raw_price_before_constraints = new_price
        new_price = self._apply_constraints(new_price, product, settings.min_margin_percent)
        change_percent = self._calculate_change_percent(product.current_price, new_price)

        if abs(change_percent) < MIN_CHANGE_THRESHOLD:
            logger.debug(f"Change too small ({change_percent}%), skipping")
            return None

        return await self._create_recommendation(
            product=product,
            user_id=user_id,
            new_price=new_price,
            change_percent=change_percent,
            reasoning=reasoning,
            competitor_id=competitor_id,
            competitor_price=competitor_price,
            settings=settings,
            signals=signals,
            raw_price_before_constraints=raw_price_before_constraints,
            apply_automatically=apply_automatically,
            preview=preview,
        )

    def why_nothing(self, product: Product, signals: MarketSignals) -> str:
        """Why generate() recommends nothing for a product that has a price, for the diagnosis."""
        competitor_price, _ = self._find_valid_competitor_price(signals.competitor_prices)
        if not competitor_price:
            return "there is no competitor price to go by"
        if self._calculate_competitor_based_price(product, competitor_price)[0] is None:
            return (
                f"the competitor's price of {competitor_price:.2f} is near yours: without a rule, a price is changed "
                f"when it is more than {ABOVE_COMPETITOR_THRESHOLD} % above or {-BELOW_COMPETITOR_THRESHOLD} % below it"
            )
        return (
            f"the price limits leave no change of {MIN_CHANGE_THRESHOLD} % or more towards the competitor's price of "
            f"{competitor_price:.2f}"
        )

    def _find_valid_competitor_price(self, competitor_prices: dict) -> tuple[Decimal | None, str | None]:
        """The lowest valid competitor price, as in a rule for any competitor, and whose it is."""
        valid = {
            comp_id: price
            for comp_id, price in competitor_prices.items()
            if price and price > 0 and price < MAX_VALID_COMPETITOR_PRICE
        }
        if not valid:
            return None, None
        comp_id, price = min(valid.items(), key=lambda item: item[1])
        logger.debug(f"Using competitor {comp_id} price: ${price}")
        return Decimal(str(price)), comp_id

    def _is_valid_current_price(self, product: Product) -> bool:
        """Check if product has valid current price."""
        if not product.current_price or product.current_price <= 0:
            logger.warning(f"Product {product.id} has invalid current_price: {product.current_price}")
            return False
        return True

    def _calculate_competitor_based_price(
        self, product: Product, competitor_price: Decimal, currency: str | None = None
    ) -> tuple[Decimal | None, str]:
        """
        Calculate new price based on competitive position.

        Returns:
            (new_price, reasoning) or (None, "") if no change needed
        """
        current = product.current_price
        diff_pct = ((current - competitor_price) / competitor_price) * Decimal("100")
        ours, theirs = amount_text(current, currency), amount_text(competitor_price, currency)

        if diff_pct > ABOVE_COMPETITOR_THRESHOLD:
            # We're significantly above competitor - suggest matching
            new_price = competitor_price * COMPETITOR_MATCH_FACTOR
            reasoning = (
                f"Your price ({ours}) is {diff_pct:.1f}% above competitor "
                f"({theirs}). Recommending price match at 98% of competitor."
            )
            logger.info(f"Product {product.id}: {diff_pct:.1f}% above competitor, suggesting decrease")
            return new_price, reasoning

        elif diff_pct < BELOW_COMPETITOR_THRESHOLD:
            # We're significantly below competitor - opportunity for increase
            new_price = current * INCREASE_FACTOR
            reasoning = (
                f"Your price ({ours}) is {abs(diff_pct):.1f}% below competitor "
                f"({theirs}). Room for a 5% price increase."
            )
            logger.info(f"Product {product.id}: {abs(diff_pct):.1f}% below competitor, suggesting increase")
            return new_price, reasoning

        else:
            # Price is competitive, no change needed
            logger.info(f"Product {product.id} price is competitive ({diff_pct:.1f}% vs competitor)")
            return None, ""

    def _apply_constraints(
        self, price: Decimal, product: Product, min_margin_percent: Decimal | None = None
    ) -> Decimal:
        """Apply the product's min/max and the merchant's minimum margin."""
        return BoundaryEnforcer.hold_inside(price, product, product.min_price, product.max_price, min_margin_percent)

    def _calculate_change_percent(self, current: Decimal, new: Decimal) -> Decimal:
        """Calculate percentage change."""
        return (((new - current) / current) * Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    async def _create_recommendation(
        self,
        product: Product,
        user_id: UUID,
        new_price: Decimal,
        change_percent: Decimal,
        reasoning: str,
        competitor_id: str | None,
        competitor_price: Decimal,
        settings: PricingSettings,
        signals: MarketSignals,
        raw_price_before_constraints: Decimal | None = None,
        *,
        apply_automatically: bool,
        preview: bool,
    ) -> PriceRecommendation:
        """Create the recommendation, and persist it unless it is a preview."""
        valid_until = datetime.now(UTC) + timedelta(hours=settings.recommendation_valid_hours)

        factors = self._build_factors(product.current_price, new_price, competitor_id, competitor_price)
        factors["currency"] = signals.currency  # of the prices in this recommendation (BUG-687)

        # Confidence (BUG-325), from one evaluation on the session: in shadow mode the fixed
        # COMPETITOR_CONFIDENCE and the breakdown of before; in live mode the session-backed one
        # (CONFIDENCE_HISTORY_MODE).
        evaluation = await self._evaluate_confidence(product.id, user_id, signals, factors["price_impacts"])
        live = evaluation.mode == LIVE_MODE
        confidence = evaluation.overall if live else COMPETITOR_CONFIDENCE
        if live:
            factors["confidence_breakdown"] = evaluation.breakdown()

        # ══════════════════════════════════════════════════════════════
        # INTELLIGENCE ENVIRONMENT: Build typed agent evidence chains
        # Same pattern as recommendation_service.py, with rule=None
        # ══════════════════════════════════════════════════════════════

        try:
            scout_output = PipelineAdapter.build_scout_output(product, signals)

            if live:
                confidence_breakdown = factors["confidence_breakdown"]
            else:
                # The fallback's confidence in force is fixed, not computed, so build a minimal
                # breakdown that PipelineAdapter.build_analyst_output() can consume (as before).
                confidence_breakdown = {
                    "components": {
                        "signal_agreement": {"score": 0.5},
                        "market_stability": {"score": 0.5},
                        "rule_confidence": {"score": 0.3},  # Lower: no rule gave the price
                        "data_quality": {"score": round(scout_output.data_completeness, 4)},
                        "historical_accuracy": {"score": 0.5},
                    },
                }

            analyst_output = PipelineAdapter.build_analyst_output(
                scout_output, confidence_breakdown, signals, rule=None
            )
            strategist_output = PipelineAdapter.build_strategist_output(
                analyst_output,
                product,
                new_price,
                change_percent,
                confidence,
                reasoning,
                factors,
                rule=None,
                raw_price_before_boundaries=raw_price_before_constraints,
            )

            # Store typed evidence in factors for record_merchant_decision()
            factors["scout_evidence"] = scout_output.to_evidence()
            factors["analyst_evidence"] = analyst_output.to_evidence()
            factors["strategist_evidence"] = strategist_output.to_evidence()

            logger.debug(f"Built typed evidence chain for competitor fallback product {product.id}")
        except Exception as e:
            logger.warning(
                f"Failed to build typed evidence for competitor fallback product {product.id}: {type(e).__name__}"
            )
            # Graceful degradation: recommendation still works,
            # just without typed evidence. record_merchant_decision()
            # falls back to old-style extraction from match_details/price_impacts.

        # ══════════════════════════════════════════════════════════════
        # END INTELLIGENCE ENVIRONMENT
        # ══════════════════════════════════════════════════════════════

        requires_approval = self.settings_service.check_requires_approval(product, change_percent, confidence, settings)

        # A highly volatile market goes to the merchant, whatever the confidence and the mode
        # (CLAUDE.md guardrail, BUG-325). Added after the evidence chain: the evidence is as before.
        manual_review = evaluation.manual_review()
        if manual_review is not None:
            requires_approval = True
            factors["manual_review_required"] = manual_review

        # BUG-923 (2026-12-29): the change ends too far from the price it started from, as on the rule path.
        past_total_change = await total_change_flag(self.db, product, new_price)
        if past_total_change is not None:
            requires_approval = True
            add_manual_review_reason(factors, past_total_change)

        # Shadow mode: the session-backed confidence, beside the one in force, for comparison only
        confidence_shadow = evaluation.shadow()
        if confidence_shadow is not None:
            factors["confidence_shadow"] = confidence_shadow

        recommendation = PriceRecommendation(
            user_id=user_id,
            product_id=product.id,
            triggered_rule_id=None,  # No rule - this is a fallback
            current_price=product.current_price,
            recommended_price=new_price,
            change_percent=change_percent,
            confidence_score=confidence,
            reasoning=reasoning,
            factors=factors,
            status=RecommendationStatus.PENDING,
            requires_approval=requires_approval,
            valid_until=valid_until,
        )

        if preview:
            return recommendation

        self.db.add(recommendation)
        await self.db.commit()
        await self.db.refresh(recommendation)

        logger.info(
            f"Generated competitor fallback for product {product.id}: "
            f"${product.current_price} → ${new_price} ({change_percent:+.1f}%), "
            f"confidence={confidence:.2f}, requires_approval={requires_approval}, "
            f"evidence_chain={'complete' if 'scout_evidence' in factors else 'partial'}"
        )

        # Auto-apply if eligible
        if apply_automatically:
            await self._try_auto_apply(recommendation, user_id, settings)

        return recommendation

    async def _evaluate_confidence(
        self, product_id: UUID, user_id: UUID, signals: MarketSignals, price_impacts: dict
    ) -> ConfidenceResult:
        """
        ConfidenceCalculator.evaluate() for the merchant's product, as a recommendation without a
        rule: rule confidence and historical accuracy are neutral (no outcome is read), and its
        reads (the price history recorded under the merchant, the sentiment) run in a SAVEPOINT.
        A failed read is caught outside the `async with` block (see
        RecommendationService._evaluate_confidence for why) and costs the history only: the
        confidence is evaluated again without reads (neutral components, no volatility reading,
        no flag, no shadow record); the automatic apply measures the price history again
        (ApprovalService._price_is_volatile). Logged with the product and the error's type only.
        """
        calculator = ConfidenceCalculator(self.db)
        try:
            async with self.db.begin_nested():
                return await calculator.evaluate(signals, price_impacts, None, user_id=user_id, product_id=product_id)
        except Exception as exc:
            logger.warning(
                "Confidence history unavailable for the competitor fallback of product %s (%s): "
                "market volatility not measured, not flagged",
                product_id,
                type(exc).__name__,
            )
        # No ids: nothing is read.
        return await calculator.evaluate(signals, price_impacts, None)

    def _build_factors(
        self, current_price: Decimal, new_price: Decimal, competitor_id: str | None, competitor_price: Decimal
    ) -> dict:
        """Build the factors dict for the recommendation."""
        price_diff_pct = ((current_price - competitor_price) / competitor_price) * Decimal("100")

        return {
            "match_details": {
                "rule_type": "competitor_fallback",
                "competitor_id": str(competitor_id) if competitor_id else None,
                "competitor_price": float(competitor_price),
                "price_diff_pct": float(price_diff_pct),
            },
            "price_impacts": {
                "competitor": float(new_price - current_price),
            },
            "confidence_breakdown": {
                "base_confidence": 0.65,
                "reason": "competitor_only",
                "note": "Lower confidence - based on competitor price only, no sentiment data",
            },
            "data_source": "competitor_only",
        }

    async def _try_auto_apply(
        self, recommendation: PriceRecommendation, user_id: UUID, settings: PricingSettings
    ) -> None:
        """
        Attempt to auto-apply if settings allow.

        A failed apply rolls the session back, which expires the recommendation and the
        product (see RecommendationService._try_auto_apply): the ids are read first, and
        after a failure both are loaded again for the callers.

        auto_approve_and_apply() checks again, on the product and the settings as stored at
        that moment (2026-12-11): a recommendation it may not apply now (AUTOMATIC_REFUSALS,
        the daily limit included since 2026-12-23) stays PENDING, and nothing failed. Both are
        loaded again then too: a price found changed after the claim rolls the session back.
        """
        if recommendation.requires_approval or not settings.auto_approve_enabled:
            return

        from services.pricing.approval_service import (
            AUTOMATIC_REFUSALS,
            ApprovalError,
            ApprovalService,
            reload_after_failed_apply,
        )

        recommendation_id, product_id = recommendation.id, recommendation.product_id
        try:
            approval_service = ApprovalService(self.db)
            await approval_service.auto_approve_and_apply(recommendation_id, user_id)
            logger.info(f"Auto-applied competitor fallback {recommendation_id}")
        except ApprovalError as e:
            if e.error_code in AUTOMATIC_REFUSALS:
                logger.info(f"Competitor fallback {recommendation_id} not applied automatically: {e.message}")
            else:
                logger.warning(
                    f"Auto-apply failed for competitor fallback {recommendation_id}: [{e.error_code}] {e.message}"
                )
            await reload_after_failed_apply(self.db, recommendation_id, product_id, e)
        except Exception as e:
            logger.warning(f"Auto-apply failed for competitor fallback {recommendation_id}: {type(e).__name__}")
            await reload_after_failed_apply(self.db, recommendation_id, product_id, e)
