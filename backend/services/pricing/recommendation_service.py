"""
Recommendation Service - Generates price recommendations based on rules and signals.

Refactored: Orchestration layer that delegates to focused sub-services.

Dependencies:
- PriceSyncService: Fetches live prices from stores (Priority 1)
- SettingsService: Manages user settings with defaults (Priority 2)
- CompetitorFallbackService: Generates competitor-only recommendations
- PriceCalculator, BoundaryEnforcer, ReasoningGenerator: Calculation helpers
- PipelineAdapter: Converts service outputs to typed agent contracts

FIX (2026-01-28) Bug #1: Always refresh product from DB before generating
recommendations to ensure current_price reflects actual database state.
FIX (2026-02-17): Wired PipelineAdapter to produce typed ScoutOutput,
AnalystOutput, StrategistOutput evidence chains on every recommendation.
Evidence is stored in factors dict → extracted by record_merchant_decision()
→ stored as JSONB on RecommendationOutcome for calibration & backward learning.
FIX (2026-02-18): Phase 5 — Wired IE orchestrator (ExperimentManager →
ScoringEngine → ContextInjector → Calibrator) as enhancement layer.
If IE is enabled and succeeds, uses its suggested price + calibrated confidence.
If IE fails or is disabled, falls back to existing PipelineAdapter flow unchanged.
FIX (2026-12-16) BUG-325 / audit-r2-4, review E1 and E-M1: the confidence calculator is
given the session, the merchant and the product (it had none, so historical accuracy and
market stability were always 0.5), and computes every component once
(ConfidenceCalculator.evaluate, see _evaluate_confidence). Shadow mode
(confidence_calculator.CONFIDENCE_HISTORY_MODE): the confidence stored and decided on is the
one of before, and the session-backed one is stored beside it in factors["confidence_shadow"].
In both modes a highly volatile market sends the change to the merchant: requires_approval,
factors["manual_review_required"], and no automatic apply (ApprovalService refuses it later too).
FIX (2026-12-16) BUG-319 / review E4: the Intelligence Environment runs only for the merchants in
services/scoring/ie_flags.IE_ENABLED_MERCHANTS, which is empty: for everyone else
_try_ie_recommendation returns None at once. No orchestrator is built, nothing is run in a thread,
and the modules create_ie_orchestrator() imports when it is called (the bandit, the calibrator, ...)
are not imported for it. The services.scoring package is still imported once, with this module.
FIX (2026-12-16) review C1, C-M1, E2: the merchant's global cooldown
(PricingSettings.global_cooldown_hours) holds a scheduled generation back: no recommendation for a
product within that time after the merchant rejected one for it, or after a price change made
through ActualPrice (see _held_back_by_cooldown). A generation the merchant starts
(requested_by_merchant=True) is not held back; ApprovalService still applies nothing
automatically inside the cooldown.
FIX (2026-12-16) pricing-r3-6: a price bound that takes the price past the rule's
max_change_percent sends the change to the merchant (see _bound_past_max_change).
FIX (2026-12-23, cross): a scheduled generation is held back too while a recommendation of the
product is being applied (see _held_back_by_cooldown); an automatic apply that the daily limit
holds back is no failed one in the log (see _try_auto_apply); and an error met on the way is
logged by its type only (its text can carry SQL, its parameters, or a store's answer).
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule
from models.product import Product

# --- Phase 5: Intelligence Environment ---
from services.scoring import ie_flags
from services.scoring.ie_orchestrator import (
    IERecommendation,
    IEStatus,
    create_ie_orchestrator,
)

from .competitor_fallback import CompetitorFallbackService
from .confidence_calculator import ConfidenceCalculator, ConfidenceResult
from .outcome_service import OutcomeService
from .pipeline_adapter import PipelineAdapter
from .price_sync_service import PriceSyncService
from .recommendation_helpers import (
    BoundaryEnforcer,
    PriceCalculator,
    ReasoningGenerator,
    add_manual_review_reason,
    is_new_price,
)
from .rule_evaluator import RuleEvaluator
from .settings_service import SettingsService
from .signal_processor import SignalProcessor
from .total_change import total_change_flag

logger = logging.getLogger(__name__)

_CENT = Decimal("0.01")


def _finite_decimal(value: Any) -> Decimal | None:
    """value as a finite Decimal (a float through its shortest text); None for no number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None


def _bound_past_max_change(product: Product, rule: PricingRule, new_price: Any) -> dict | None:
    """
    The manual-review reason of a recommended price that a price bound took past the rule's
    max_change_percent (pricing-r3-6), or None.

    BoundaryEnforcer caps the rule's change at max_change_percent, rounds the price to the cent,
    and then holds it between min_price and max_price (the rule's, else the product's), which win
    (CLAUDE.md: never below min_price or above max_price). A minimum above the capped price raises
    it past the cap (10.00 with a minimum of 15.00 and a 10 % cap: +50 %); a maximum below it
    lowers it past the cap. The capped range is rounded to the cent as BoundaryEnforcer rounds the
    price: a price outside it was moved there by a bound (above it, by the minimum; below it, by
    the maximum), while a change past the cap by the rounding alone is not a bound's (9.99 with a
    10 % cap: 10.99, +10.01 %). Values that are not numbers decide nothing (None).
    """
    current = _finite_decimal(product.current_price)
    price = _finite_decimal(new_price)
    cap = _finite_decimal(rule.max_change_percent)
    if current is None or price is None or cap is None or current <= 0 or cap < 0:
        return None
    max_change = cap / 100
    lowest = (current * (1 - max_change)).quantize(_CENT, rounding=ROUND_HALF_UP)
    highest = (current * (1 + max_change)).quantize(_CENT, rounding=ROUND_HALF_UP)
    if price > highest:
        bound = "min_price"
    elif price < lowest:
        bound = "max_price"
    else:
        return None
    change = ((price - current) / current * 100).quantize(_CENT, rounding=ROUND_HALF_UP)
    return {
        "source": "max_change_exceeded",
        "bound": bound,
        "change_percent": float(change),
        "max_change_percent": float(cap),
    }


class RecommendationService:
    """Generates and manages price recommendations."""

    def __init__(self, db: AsyncSession):
        self.db = db

        # Core evaluation services
        self.rule_evaluator = RuleEvaluator(db)
        self.signal_processor = SignalProcessor(db)
        self.confidence_calculator = ConfidenceCalculator(db)

        # Specialized sub-services
        self.price_sync = PriceSyncService(db)
        self.settings_service = SettingsService(db)
        self.competitor_fallback = CompetitorFallbackService(db)

    async def generate_recommendation(
        self,
        product: Product,
        user_id: UUID,
        *,
        requested_by_merchant: bool = False,
        apply_automatically: bool = True,
    ) -> PriceRecommendation | None:
        """
        Generate a price recommendation for a product.

        Flow:
        1. Refresh product from DB to ensure fresh data
        2. Sync live price from store (if connected)
        3. Check for existing pending recommendations, and (2026-12-16) the merchant's global
           cooldown (_held_back_by_cooldown), unless the merchant asked for this generation
        4. Gather market signals
        5. Find the first pricing rule that matches and gives a price (the product's own is one too)
        6. Without such a rule, try competitor fallback
        7. Calculate price and create recommendation
        8. Auto-apply if settings allow

        requested_by_merchant: True when the merchant asked for this generation (the Generate
        buttons, the diagnosis): the global cooldown does not hold it back, nor does an apply in
        progress, and what it creates is still not applied automatically then (ApprovalService).
        False, the default, for the scheduled runs (the hourly generation, the competitor-price
        check).

        apply_automatically: False leaves what it creates pending, whatever the merchant's settings
        (the diagnosis, a GET: it changed prices, 2026-12-24).
        """
        # =============================================================
        # BUGFIX (2026-01-28): Always refresh product from DB first
        # =============================================================
        await self.db.refresh(product)
        logger.debug(f"Refreshed product {product.id} from DB: current_price=${product.current_price}")

        # Step 2: Try to sync with live store price (may update DB + product object)
        price_synced = await self.price_sync.sync_product_price(product, user_id)
        if price_synced:
            logger.info(f"Product {product.id} price synced from store: ${product.current_price}")

        # Step 3: Check for existing pending recommendation
        if await self._has_pending_recommendation(product.id, user_id):
            logger.debug(f"Product {product.id} already has pending recommendation")
            return None

        # Step 3b (2026-12-16, review C1/C-M1/E2): the merchant's global cooldown (and, 2026-12-23,
        # an apply in progress), on the rule path and the competitor fallback alike. Not for a
        # generation the merchant asked for.
        if not requested_by_merchant:
            held_back = await self._held_back_by_cooldown(product.id, user_id)
            if held_back is not None:
                logger.info(f"No recommendation for product {product.id}: {held_back}")
                return None

        return await self._recommend(product, user_id, apply_automatically=apply_automatically)

    async def preview_recommendation(self, product: Product, user_id: UUID) -> PriceRecommendation | None:
        """
        What a generation the merchant asks for would recommend now, by the same steps, for the
        diagnosis. Nothing is stored (BUG-1039): a pending recommendation is one that the next hourly
        run may apply, and it starts its rule's cooldown. One that is pending already stops a
        generation, and not the preview. product: PriceSyncService.as_in_the_store.
        """
        return await self._recommend(product, user_id, preview=True)

    async def _recommend(
        self, product: Product, user_id: UUID, *, apply_automatically: bool = True, preview: bool = False
    ) -> PriceRecommendation | None:
        """The steps of a generation from the signals on. preview: what they give is not stored."""
        how = {"preview": True} if preview else {"apply_automatically": apply_automatically}

        # Step 4: Gather market signals (degrade gracefully on upstream failure)
        try:
            signals = await self.signal_processor.gather_signals(product)
        except Exception as e:
            logger.warning(
                "Signal gathering failed for product %s, proceeding with empty signals: %s",
                product.id,
                type(e).__name__,
            )
            from .rule_evaluator import MarketSignals

            signals = MarketSignals()

        # Step 5: Find matching rule
        result = await self.rule_evaluator.find_matching_rule(product, user_id, signals)

        # Step 6: No rule matched and gave a price - try competitor fallback
        if not result or result[0] is None:
            logger.info(f"No rule gave a price for product {product.id}, trying competitor fallback")
            return await self.competitor_fallback.generate(product, user_id, signals, **how)

        rule, match_details = result

        # Step 7: Generate rule-based recommendation
        return await self._create_rule_based_recommendation(product, user_id, rule, match_details, signals, **how)

    async def _has_pending_recommendation(self, product_id: UUID, user_id: UUID) -> bool:
        """Check if pending recommendation already exists."""
        stmt = (
            select(PriceRecommendation)
            .where(PriceRecommendation.product_id == product_id)
            .where(PriceRecommendation.user_id == user_id)
            .where(PriceRecommendation.status == RecommendationStatus.PENDING)
            .where(PriceRecommendation.valid_until > datetime.now(UTC))
        )
        result = await self.db.execute(stmt)
        return result.scalars().first() is not None

    async def _held_back_by_cooldown(self, product_id: UUID, user_id: UUID) -> str | None:
        """
        Why a scheduled generation creates no recommendation for the product now, or None
        (review C1, C-M1, E2, 2026-12-16).

        The merchant's global cooldown (PricingSettings.global_cooldown_hours, 24 by default; 0, None
        or a negative value: none; approval_service.global_cooldown) holds generation back for that
        long after:
          * a price change of the product made through ActualPrice, as its PriceHistory reason
            says (approval_service.COOLDOWN_CHANGE_REASONS: an applied recommendation, a price the
            merchant set or pushed in ActualPrice, ...); a price read from the store (sync), an
            import or a product's first price is not one;
          * the merchant's rejection of a recommendation for the product (ApprovalService.reject,
            which writes REJECTED with reviewed_at).
        Until then a price the merchant rejected came back at the next hourly run, through a rule
        whose own cooldown had passed or through the competitor fallback.

        And, whatever the cooldown, while a recommendation of the product is being applied
        (approval_service.being_applied, 2026-12-23): the store may have its price already, and the
        history row that starts the cooldown is written only when the apply ends. After an apply
        that died past its push, another price was recommended, and applied, at once.
        """
        from services.pricing.approval_service import (
            being_applied,
            changed_through_actualprice_since,
            global_cooldown,
            rejected_since,
        )

        if await being_applied(self.db, product_id, user_id):
            return "a recommendation for it is being applied"
        cooldown = global_cooldown(await self.settings_service.for_reading(user_id))
        if cooldown is None:
            return None
        since = datetime.now(UTC) - cooldown
        if await changed_through_actualprice_since(self.db, product_id, user_id, since):
            return "its price was changed through ActualPrice within the global cooldown"
        if await rejected_since(self.db, product_id, user_id, since):
            return "the merchant rejected a recommendation for it within the global cooldown"
        return None

    # =========================================================================
    # Phase 5: Intelligence Environment Enhancement Layer
    # =========================================================================

    async def _try_ie_recommendation(
        self,
        product: Product,
        signals,
        rule: PricingRule | None,
    ) -> IERecommendation | None:
        """
        Try to get an IE-enhanced recommendation.

        Returns IERecommendation if IE is enabled and succeeds,
        None if IE is disabled or fails (caller falls back to existing flow).

        The IE orchestrator runs:
          ExperimentManager → ScoringEngine → ContextInjector → Calibrator

        All components have circuit breakers — if any single component fails,
        the others continue. If the overall pipeline fails, we return None
        and the existing PipelineAdapter flow handles the recommendation.

        BUG-319 / review E4 (2026-12-16): only for a merchant in
        services/scoring/ie_flags.IE_ENABLED_MERCHANTS (empty: nobody). For anyone else this returns
        None at once: no orchestrator or component is built, create_ie_orchestrator()'s own imports
        (the bandit, the experiment manager, the strategies, the calibrator, the context injector)
        are not run, the scoring engine is not run in a thread, nothing is logged. The orchestrator
        raised for every product (BUG-319), so the rule's price was used anyway; the IE's cost and
        its WARNING came on every recommendation of the hourly run.
        """
        if not ie_flags.ie_enabled_for(product.user_id):
            return None
        try:
            # Build product context for the IE orchestrator
            competitor_prices = []
            if hasattr(signals, "competitor_prices"):
                competitor_prices = [float(p.price) for p in (signals.competitor_prices or []) if hasattr(p, "price")]
            elif isinstance(signals, dict) and "competitor_prices" in signals:
                competitor_prices = [
                    float(p.price) if hasattr(p, "price") else float(p)
                    for p in (signals.get("competitor_prices") or [])
                ]

            product_context = {
                "product_id": str(product.id),
                "merchant_id": str(product.merchant_id) if hasattr(product, "merchant_id") else str(product.user_id),
                "category_id": str(product.category_id) if getattr(product, "category_id", None) else None,
                "current_price": float(product.current_price),
                "cost": float(product.cost) if getattr(product, "cost", None) else None,
                "competitor_prices": competitor_prices,
                "historical_sales": getattr(signals, "historical_sales", [])
                if not isinstance(signals, dict)
                else signals.get("historical_sales", []),
                "sentiment_score": getattr(signals, "sentiment_score", None)
                if not isinstance(signals, dict)
                else signals.get("sentiment_score"),
                "review_count": getattr(signals, "review_count", None)
                if not isinstance(signals, dict)
                else signals.get("review_count"),
                "search_volume_trend": getattr(signals, "search_volume_trend", None)
                if not isinstance(signals, dict)
                else signals.get("search_volume_trend"),
            }

            # Create orchestrator with DB session factory
            orchestrator = create_ie_orchestrator(
                db_session_factory=lambda: self.db,
            )

            # Generate IE recommendation
            ie_result = await asyncio.to_thread(orchestrator.generate_recommendation, product_context)

            if ie_result.status in (IEStatus.SUCCESS, IEStatus.PARTIAL):
                logger.info(
                    "IE recommendation for product %s: %s → %s (conf: %.3f, status: %s, duration: %dms)",
                    product.id,
                    ie_result.current_price,
                    ie_result.suggested_price,
                    ie_result.calibrated_confidence,
                    ie_result.status.value,
                    ie_result.total_duration_ms,
                )
                return ie_result
            else:
                logger.info(
                    "IE returned %s for product %s, falling back to existing pipeline",
                    ie_result.status.value,
                    product.id,
                )
                return None

        except Exception as exc:
            logger.warning(
                "IE orchestrator failed for product %s: %s. Falling back to existing pipeline.",
                product.id,
                type(exc).__name__,
            )
            return None

    # =========================================================================
    # Confidence (BUG-325)
    # =========================================================================

    async def _evaluate_confidence(
        self, product_id: UUID, user_id: UUID, signals, price_impacts: dict, rule_type: str
    ) -> ConfidenceResult:
        """
        ConfidenceCalculator.evaluate() for the merchant's product, on this session.

        Its reads (price history, sentiment, outcomes) run in a SAVEPOINT, and a failed one costs
        the history only: the error leaves the `async with` block, SQLAlchemy rolls back to the
        savepoint, and it is caught here, outside the block (caught inside, the block would end
        with RELEASE SAVEPOINT, which PostgreSQL refuses in an aborted transaction, and the
        request's transaction would stay aborted). The confidence is then evaluated without
        reads: historical accuracy and market stability neutral, no volatility reading, no
        shadow record. Logged with the product and the error's type only (a database error's
        text can carry SQL, its parameters and the server's details).
        """
        try:
            async with self.db.begin_nested():
                return await self.confidence_calculator.evaluate(
                    signals, price_impacts, rule_type, user_id=user_id, product_id=product_id
                )
        except Exception as exc:
            logger.warning(
                "Confidence history unavailable for product %s (%s): evaluated without it",
                product_id,
                type(exc).__name__,
            )
        # No ids: nothing is read.
        return await self.confidence_calculator.evaluate(signals, price_impacts, rule_type)

    # =========================================================================
    # Rule-Based Recommendation (with IE enhancement)
    # =========================================================================

    async def _create_rule_based_recommendation(
        self,
        product: Product,
        user_id: UUID,
        rule: PricingRule,
        match_details: dict,
        signals,
        *,
        apply_automatically: bool = True,
        preview: bool = False,
    ) -> PriceRecommendation | None:
        """Create recommendation based on a matched pricing rule. preview: it is returned, not stored."""
        # Calculate new price. A product without a price has none to change (a change in percent of 0).
        new_price = (
            PriceCalculator.calculate_new_price(product, rule, signals, match_details)
            if product.current_price
            else None
        )

        if new_price is None or new_price == product.current_price:
            logger.debug(
                f"No price change needed for product {product.id}: "
                f"current=${product.current_price}, calculated=${new_price}"
            )
            return None

        # ── Capture raw price before boundary enforcement ──
        raw_price_before_boundaries = new_price

        # Apply boundaries, the merchant's minimum margin among them (BUG-520)
        read_settings = self.settings_service.for_reading if preview else self.settings_service.get_or_create
        settings = await read_settings(user_id)
        new_price = BoundaryEnforcer.apply_boundaries(new_price, product, rule, settings.min_margin_percent)
        change_percent = BoundaryEnforcer.calculate_change_percent(product.current_price, new_price)

        # At a bound already: a recommendation of 0 % would wait for the merchant every cooldown
        # (2026-12-24). Less than half a cent is 0.00, which is no price. The IE, when it is on, may
        # still name another price below.
        if not is_new_price(new_price, product) and not ie_flags.ie_enabled_for(product.user_id):
            logger.debug(f"No new price left for product {product.id} inside the bounds of rule {rule.id}")
            return None

        # Calculate confidence, and its breakdown (feeds AnalystOutput): the one in force
        # (CONFIDENCE_HISTORY_MODE), from one evaluation on the session (BUG-325)
        price_impacts = self.signal_processor.calculate_price_impact(signals, product)
        confidence_result = await self._evaluate_confidence(
            product.id, user_id, signals, price_impacts, rule.rule_type.value
        )
        confidence = confidence_result.overall
        confidence_breakdown = confidence_result.breakdown()

        # ══════════════════════════════════════════════════════════════
        # PHASE 5: Try IE-enhanced recommendation
        # If IE succeeds, override price + confidence with IE values.
        # If IE fails, continue with existing PipelineAdapter flow.
        # ══════════════════════════════════════════════════════════════

        ie_result = await self._try_ie_recommendation(product, signals, rule)
        ie_was_used = False

        if ie_result is not None:
            # IE succeeded — use its suggested price and calibrated confidence
            ie_suggested_price = Decimal(str(ie_result.suggested_price))

            # Still enforce boundaries for safety (merchant guardrails)
            new_price = BoundaryEnforcer.apply_boundaries(
                ie_suggested_price, product, rule, settings.min_margin_percent
            )
            change_percent = BoundaryEnforcer.calculate_change_percent(product.current_price, new_price)

            # Override confidence with IE's calibrated confidence
            confidence = ie_result.calibrated_confidence
            ie_was_used = True

            logger.info(
                "Using IE recommendation for product %s: %s → %s (IE conf: %.3f)",
                product.id,
                product.current_price,
                new_price,
                confidence,
            )

        # The IE named no new price either, or failed.
        if not is_new_price(new_price, product):
            logger.debug(f"No new price for product {product.id} from rule {rule.id} and the IE")
            return None

        # ══════════════════════════════════════════════════════════════
        # INTELLIGENCE ENVIRONMENT: Build typed agent evidence chains
        # (runs regardless of IE — provides structured evidence for
        #  record_merchant_decision → calibration → backward learning)
        # ══════════════════════════════════════════════════════════════

        try:
            scout_output = PipelineAdapter.build_scout_output(product, signals)
            analyst_output = PipelineAdapter.build_analyst_output(scout_output, confidence_breakdown, signals, rule)
        except Exception as e:
            logger.warning(f"Failed to build Scout/Analyst outputs: {type(e).__name__}")
            scout_output = None
            analyst_output = None

        # Build factors dict (includes typed evidence when available)
        factors = {
            "match_details": match_details,
            "price_impacts": price_impacts,
            "confidence_breakdown": confidence_breakdown,
            "currency": signals.currency,  # of the prices in this recommendation (BUG-687)
        }

        # ── Phase 5: Store IE metadata in factors ──
        if ie_was_used and ie_result is not None:
            factors["ie_status"] = ie_result.status.value
            factors["ie_pipeline_version"] = ie_result.pipeline_version
            factors["ie_calibrated_confidence"] = ie_result.calibrated_confidence
            factors["ie_raw_confidence"] = ie_result.raw_confidence
            factors["ie_total_duration_ms"] = ie_result.total_duration_ms

            if ie_result.experiment:
                factors["ie_experiment"] = {
                    "strategy_name": ie_result.experiment.strategy_name,
                    "arm_index": ie_result.experiment.arm_index,
                    "is_exploration": ie_result.experiment.is_exploration,
                }

            if ie_result.calibration:
                factors["ie_calibration"] = {
                    "method": ie_result.calibration.calibration_method,
                    "sample_count": ie_result.calibration.sample_count,
                    "is_reliable": ie_result.calibration.is_reliable,
                }

            if ie_result.warnings:
                factors["ie_warnings"] = ie_result.warnings

            if ie_result.timings:
                factors["ie_timings"] = {
                    t.component: {
                        "duration_ms": t.duration_ms,
                        "success": t.success,
                        "error": t.error,
                    }
                    for t in ie_result.timings
                }

        # Generate reasoning
        reasoning = ReasoningGenerator.generate(product, rule, match_details, new_price, change_percent, signals)

        # Build StrategistOutput (needs reasoning + factors)
        try:
            if analyst_output is not None and scout_output is not None:
                strategist_output = PipelineAdapter.build_strategist_output(
                    analyst_output,
                    product,
                    new_price,
                    change_percent,
                    confidence,
                    reasoning,
                    factors,
                    rule,
                    raw_price_before_boundaries,
                )
                # Store typed evidence in factors for record_merchant_decision()
                factors["scout_evidence"] = scout_output.to_evidence()
                factors["analyst_evidence"] = analyst_output.to_evidence()
                factors["strategist_evidence"] = strategist_output.to_evidence()
            else:
                strategist_output = None
                factors["scout_evidence"] = None
                factors["analyst_evidence"] = None
                factors["strategist_evidence"] = None
        except Exception as e:
            logger.warning(f"Failed to build Strategist output: {type(e).__name__}")
            strategist_output = None
            factors["scout_evidence"] = None
            factors["analyst_evidence"] = None
            factors["strategist_evidence"] = None

        # ══════════════════════════════════════════════════════════════
        # END INTELLIGENCE ENVIRONMENT
        # ══════════════════════════════════════════════════════════════

        valid_until = datetime.now(UTC) + timedelta(hours=settings.recommendation_valid_hours)

        # Check approval requirement
        requires_approval = self.settings_service.check_requires_approval(product, change_percent, confidence, settings)

        # A highly volatile market goes to the merchant, whatever the confidence and the mode
        # (CLAUDE.md guardrail). Added after the evidence chain was built: the evidence is as before.
        manual_review = confidence_result.manual_review()
        if manual_review is not None:
            requires_approval = True
            factors["manual_review_required"] = manual_review

        # pricing-r3-6 (2026-12-16): a bound took the price (the rule's, or the IE's) past the rule's
        # max change: the merchant decides. Added to a reason already there.
        bound_past_cap = _bound_past_max_change(product, rule, new_price)
        if bound_past_cap is not None:
            requires_approval = True
            add_manual_review_reason(factors, bound_past_cap)

        # BUG-923 (2026-12-29): the change ends too far from the price it started from.
        past_total_change = await total_change_flag(self.db, product, new_price)
        if past_total_change is not None:
            requires_approval = True
            add_manual_review_reason(factors, past_total_change)

        # Shadow mode: the session-backed confidence, beside the one in force, for comparison only
        confidence_shadow = confidence_result.shadow()
        if confidence_shadow is not None:
            factors["confidence_shadow"] = confidence_shadow

        # Create recommendation
        recommendation = PriceRecommendation(
            user_id=user_id,
            product_id=product.id,
            triggered_rule_id=rule.id,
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

        # Update rule's last_triggered_at. Written first: the recommendation would lock the product before the
        # rule, and a deletion takes them the other way round (services/pricing/row_locks.py).
        rule.last_triggered_at = datetime.now(UTC)
        self.db.add(rule)
        await self.db.flush()

        self.db.add(recommendation)
        await self.db.commit()
        await self.db.refresh(recommendation)

        evidence_status = "ie+pipeline" if ie_was_used else ("pipeline" if strategist_output else "partial")
        logger.info(
            f"Recommendation created for product {product.id}: "
            f"${product.current_price} → ${new_price} ({change_percent:+.1f}%), "
            f"confidence={confidence:.2f}, requires_approval={requires_approval}, "
            f"evidence_chain={evidence_status}"
        )

        # Auto-apply if eligible
        if apply_automatically and not requires_approval and settings.auto_approve_enabled:
            await self._try_auto_apply(recommendation, user_id)

        return recommendation

    async def _try_auto_apply(self, recommendation: PriceRecommendation, user_id: UUID) -> None:
        """
        Attempt to auto-approve and apply recommendation.

        A failed apply rolls the session back (a failed push does), which expires every
        instance loaded in it. Until 2026-12-10 the except branch then read recommendation.id,
        which raised MissingGreenlet out of generate_recommendation, and the callers that
        read the recommendation or the product afterwards raised too (generate-all
        answered 500). The ids are now read first, and after a failure both are loaded again.

        auto_approve_and_apply() checks again, on the product and the settings as stored at
        that moment (2026-12-11): a recommendation it may not apply now (AUTOMATIC_REFUSALS,
        the daily limit included since 2026-12-23) stays PENDING, and nothing failed. Both are
        loaded again then too: a price found changed after the claim rolls the session back.
        """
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
            logger.info(f"Auto-applied recommendation {recommendation_id}")
        except ApprovalError as e:
            if e.error_code in AUTOMATIC_REFUSALS:
                logger.info(f"Recommendation {recommendation_id} not applied automatically: {e.message}")
            else:
                logger.warning(
                    f"Auto-apply failed for recommendation {recommendation_id}: [{e.error_code}] {e.message}"
                )
            await reload_after_failed_apply(self.db, recommendation_id, product_id, e)
        except Exception as e:
            logger.warning(f"Auto-apply failed for recommendation {recommendation_id}: {type(e).__name__}")
            await reload_after_failed_apply(self.db, recommendation_id, product_id, e)

    # =========================================================================
    # Query Methods
    # =========================================================================

    async def get_pending_recommendations(
        self, user_id: UUID, product_id: UUID | None = None, limit: int = 20, offset: int = 0
    ) -> list[PriceRecommendation]:
        """Get pending recommendations for a user."""
        stmt = (
            select(PriceRecommendation)
            .where(PriceRecommendation.user_id == user_id)
            .where(PriceRecommendation.status == RecommendationStatus.PENDING)
            .where(PriceRecommendation.valid_until > datetime.now(UTC))
        )

        if product_id:
            stmt = stmt.where(PriceRecommendation.product_id == product_id)

        stmt = stmt.order_by(PriceRecommendation.created_at.desc())
        stmt = stmt.offset(offset).limit(limit)

        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def expire_old_recommendations(self) -> int:
        """Mark expired recommendations. Returns count of expired.

        One UPDATE: an apply that claims a recommendation meanwhile (ApprovalService._claim) keeps it.
        Each leaves an outcome (BUG-925), and so does one that an approval found expired.
        """
        result = await self.db.execute(
            update(PriceRecommendation)
            .where(PriceRecommendation.status == RecommendationStatus.PENDING)
            .where(PriceRecommendation.applied_at.is_(None))
            .where(PriceRecommendation.valid_until <= datetime.now(UTC))
            .values(status=RecommendationStatus.EXPIRED)
            .execution_options(synchronize_session=False)
        )
        expired = result.rowcount
        await self.db.commit()
        await OutcomeService(self.db).record_expired()

        logger.info(f"Expired {expired} old recommendations")
        return expired
