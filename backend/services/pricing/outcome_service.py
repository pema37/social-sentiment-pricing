"""
Outcome Service - Records and analyzes recommendation outcomes.

Core service: record_outcome, get_outcomes, rule performance, accuracy stats.
Intelligence environment methods split into sibling modules:
  - outcome_measurement.py  → background job interface (7d/14d/30d windows)
  - outcome_calibration.py  → backward learning (confidence, elasticity, merchant patterns)
  - outcome_benchmarks.py   → cross-merchant intelligence (category benchmarks, data gaps)

FIX (2026-02-17): Added record_merchant_decision() for feedback loop entry point.
FIX (2026-02-17): Typed evidence extraction with backward compat for old recommendations.
FIX (2026-12-29, BUG-925): A recommendation that ran out without a decision has an outcome too (EXPIRED).
It is for the learning jobs only: the merchant's lists and figures leave it out (ANSWERED).
"""

import contextlib
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from math import sqrt
from uuid import UUID

from sqlalchemy import case
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import func, select

from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule
from models.product import Product
from models.recommendation_outcome import (
    MeasurementStatus,
    MerchantDecision,
    OutcomeLabel,
    RecommendationOutcome,
    RecommendationSource,
)
from services.integration.store_currency import product_currencies
from services.pricing.row_locks import keep

logger = logging.getLogger(__name__)

# The merchant decisions after which the recommendation's price (or the merchant's own) was
# applied to the store: the outcomes whose sales are measured and that the feedback loop
# learns from.
APPLIED_DECISIONS = (
    MerchantDecision.ACCEPTED.value,
    MerchantDecision.MODIFIED.value,
    MerchantDecision.AUTO_APPLIED.value,
)

# The outcomes a merchant sees and is given figures of: not those of recommendations nobody answered,
# which soon outnumber the others and have nothing to show.
ANSWERED = RecommendationOutcome.merchant_decision != MerchantDecision.EXPIRED.value

# How many expired recommendations are recorded per round trip, and how long after they ran out.
_EXPIRED_BATCH = 200
_EXPIRED_LOOKBACK = timedelta(days=2)


class OutcomeService:
    # Thresholds for outcome classification
    POSITIVE_THRESHOLD = Decimal("0.02")  # 2% improvement
    NEGATIVE_THRESHOLD = Decimal("-0.02")  # 2% decline
    # How far sales must move, in standard deviations, to say more than chance does (BUG-741). A price change that
    # changes nothing then gets a verdict 1 time in 10. From 3 sales on, whatever the change, it got one 9 times in 10.
    BEYOND_CHANCE = Decimal("1.64")

    def __init__(self, db: AsyncSession):
        self.db = db

    # ──────────────────────────────────────────────
    # RECORD OUTCOME (updated with intelligence env fields)
    # ──────────────────────────────────────────────

    async def record_outcome(
        self,
        recommendation_id: UUID,
        user_id: UUID,
        sales_count_before: int,
        units_sold_before: int,
        revenue_before: Decimal,
        sales_count_after: int,
        units_sold_after: int,
        revenue_after: Decimal,
        measurement_window_hours: int = 48,
        # ── New: merchant decision tracking ──
        merchant_decision: str = MerchantDecision.ACCEPTED.value,
        actual_price_set: Decimal | None = None,
        # ── New: confidence decomposition ──
        confidence_elasticity: float | None = None,
        confidence_position: float | None = None,
        confidence_urgency: float | None = None,
        confidence_data_quality: float | None = None,
        # ── New: analyst scoring snapshot ──
        elasticity_estimate: float | None = None,
        urgency_score: float | None = None,
        sentiment_score: float | None = None,
        competitive_position_index: float | None = None,
        competitor_count: int | None = None,
        data_completeness: float | None = None,
        # ── New: agent evidence chain ──
        scout_evidence: dict | None = None,
        analyst_evidence: dict | None = None,
        strategist_evidence: dict | None = None,
        # ── New: cross-merchant fields ──
        product_category: str | None = None,
        store_platform: str | None = None,
        # ── New: recommendation source ──
        recommendation_source: str = RecommendationSource.RULE_BASED.value,
        # ── New: margin ──
        margin_before: Decimal | None = None,
    ) -> RecommendationOutcome:
        """Record the outcome of an applied recommendation."""

        # Get recommendation
        recommendation = await self.db.get(PriceRecommendation, recommendation_id)
        if not recommendation:
            raise ValueError("Recommendation not found")
        if recommendation.user_id != user_id:
            raise ValueError("Recommendation not found")
        if recommendation.status != RecommendationStatus.APPLIED:
            raise ValueError("Recommendation was not applied")

        # Check if outcome already recorded
        stmt = select(RecommendationOutcome).where(RecommendationOutcome.recommendation_id == recommendation_id)
        result = await self.db.execute(stmt)
        existing = result.scalars().first()
        if existing:
            raise ValueError("Outcome already recorded for this recommendation")

        # Get rule info if available
        rule_type = None
        if recommendation.triggered_rule_id:
            rule = await self.db.get(PricingRule, recommendation.triggered_rule_id)
            if rule:
                rule_type = rule.rule_type.value if hasattr(rule.rule_type, "value") else str(rule.rule_type)

        # Calculate changes
        revenue_change = revenue_after - revenue_before
        revenue_change_percent = None
        if revenue_before > 0:
            revenue_change_percent = ((revenue_after - revenue_before) / revenue_before * 100).quantize(Decimal("0.01"))

        units_change = units_sold_after - units_sold_before
        units_change_percent = None
        if units_sold_before > 0:
            units_change_percent = Decimal(
                str((units_sold_after - units_sold_before) / units_sold_before * 100)
            ).quantize(Decimal("0.01"))

        # Calculate avg daily metrics
        days = max(measurement_window_hours / 24, 1)
        avg_daily_before = Decimal(str(units_sold_before / days)).quantize(Decimal("0.01"))
        avg_daily_after = Decimal(str(units_sold_after / days)).quantize(Decimal("0.01"))

        # Calculate outcome score and label
        outcome_score, outcome_label = self._calculate_outcome(
            revenue_before, revenue_after, units_sold_before, units_sold_after, recommendation.change_percent
        )

        now = datetime.now(UTC)

        # Calculate merchant modification if they changed the price
        merchant_modification_percent = None
        if actual_price_set is not None and recommendation.recommended_price > 0:
            diff = actual_price_set - recommendation.recommended_price
            merchant_modification_percent = float(
                (diff / recommendation.recommended_price * 100).quantize(Decimal("0.01"))
            )
            # Auto-detect modification vs straight accept
            if merchant_decision == MerchantDecision.ACCEPTED.value and abs(merchant_modification_percent) > 1.0:
                merchant_decision = MerchantDecision.MODIFIED.value

        outcome = RecommendationOutcome(
            user_id=user_id,
            recommendation_id=recommendation_id,
            product_id=recommendation.product_id,
            rule_id=recommendation.triggered_rule_id,
            rule_type=rule_type,
            recommendation_source=recommendation_source,
            price_before=recommendation.current_price,
            price_after=recommendation.recommended_price,
            price_change_percent=recommendation.change_percent,
            sales_count_before=sales_count_before,
            units_sold_before=units_sold_before,
            revenue_before=revenue_before,
            avg_daily_sales_before=avg_daily_before,
            sales_count_after=sales_count_after,
            units_sold_after=units_sold_after,
            revenue_after=revenue_after,
            avg_daily_sales_after=avg_daily_after,
            revenue_change=revenue_change,
            revenue_change_percent=revenue_change_percent,
            units_change=units_change,
            units_change_percent=units_change_percent,
            outcome_score=outcome_score,
            outcome_label=outcome_label,
            original_confidence=recommendation.confidence_score,
            # Confidence decomposition
            confidence_elasticity=confidence_elasticity,
            confidence_position=confidence_position,
            confidence_urgency=confidence_urgency,
            confidence_data_quality=confidence_data_quality,
            # Analyst scoring snapshot
            elasticity_estimate=elasticity_estimate,
            urgency_score=urgency_score,
            sentiment_score=sentiment_score,
            competitive_position_index=competitive_position_index,
            competitor_count=competitor_count,
            data_completeness=data_completeness,
            # Merchant decision
            merchant_decision=merchant_decision,
            actual_price_set=actual_price_set or recommendation.recommended_price,
            merchant_modification_percent=merchant_modification_percent,
            decided_at=now,
            # Agent evidence chain
            scout_evidence=scout_evidence,
            analyst_evidence=analyst_evidence,
            strategist_evidence=strategist_evidence,
            # Cross-merchant fields
            product_category=product_category,
            store_platform=store_platform,
            # Margin
            margin_before=margin_before,
            # Measurement state
            measurement_status=MeasurementStatus.DECISION_RECORDED.value,
            price_applied_at=recommendation.applied_at or now,
            measurement_window_hours=measurement_window_hours,
            measured_at=now,
        )

        await self._add(outcome)
        await self.db.commit()
        await self.db.refresh(outcome)

        return outcome

    # ──────────────────────────────────────────────
    # OUTCOME CALCULATION
    # ──────────────────────────────────────────────

    def _calculate_outcome(
        self,
        revenue_before: Decimal,
        revenue_after: Decimal,
        units_before: int,
        units_after: int,
        price_change_percent: Decimal,
        scale: Decimal = Decimal("1"),
    ) -> tuple[Decimal, OutcomeLabel]:
        """
        Calculate outcome score (-1 to 1) and label.

        Inconclusive, with score 0, while chance explains the change: sales go up and down from week to week by about
        the square root of their number, whatever the price does. `scale` is what the sales before were multiplied by
        to stand for a period as long as the one after.
        """
        if revenue_before > 0:
            revenue_ratio = (revenue_after - revenue_before) / revenue_before
        else:
            revenue_ratio = Decimal("1") if revenue_after > 0 else Decimal("0")

        if units_before > 0:
            units_ratio = Decimal(str((units_after - units_before) / units_before))
        else:
            units_ratio = Decimal("1") if units_after > 0 else Decimal("0")

        score = revenue_ratio * Decimal("0.7") + units_ratio * Decimal("0.3")

        before, after = Decimal(units_before), Decimal(units_after)
        became = before * (1 + score) if before else after  # what the score says those sales have become
        by_chance = (before * scale + (became**2 / after if after else 0)).sqrt()
        if abs(became - before) <= self.BEYOND_CHANCE * by_chance:
            return Decimal("0"), OutcomeLabel.INCONCLUSIVE

        score = max(Decimal("-1"), min(Decimal("1"), score))
        score = score.quantize(Decimal("0.01"))

        if score >= self.POSITIVE_THRESHOLD:
            label = OutcomeLabel.POSITIVE
        elif score <= self.NEGATIVE_THRESHOLD:
            label = OutcomeLabel.NEGATIVE
        else:
            label = OutcomeLabel.NEUTRAL

        return score, label

    # ──────────────────────────────────────────────
    # MEASUREMENT WINDOWS (baseline + label)
    # ──────────────────────────────────────────────

    @staticmethod
    def record_baseline(outcome: RecommendationOutcome, revenue: Decimal, units: int, hours: int) -> None:
        """Set the outcome's baseline: the product's sales over the `hours` before the price change.

        record_merchant_decision writes none (revenue_before 0, measurement_window_hours 0);
        the measurement task fetches it before the first window it measures. Not committed:
        the caller commits it with the window.
        """
        outcome.revenue_before = Decimal(revenue)
        outcome.units_sold_before = int(units)
        outcome.measurement_window_hours = hours
        outcome.avg_daily_sales_before = Decimal(str(int(units) / max(hours / 24, 1))).quantize(Decimal("0.01"))

    def label_window(
        self,
        outcome: RecommendationOutcome,
        window_days: int,
        revenue: Decimal,
        units: int,
    ) -> tuple[Decimal, OutcomeLabel]:
        """Score and label the outcome from a completed measurement window, and set them on it.

        Fixed 2026-12-11: nothing wrote outcome_label after a window was measured, so every
        outcome stayed INCONCLUSIVE. The rule is record_outcome's (_calculate_outcome) on
        periods of equal length: the baseline (revenue_before and units_sold_before over
        measurement_window_hours) is scaled to the window, as
        OutcomeMeasurementService._calculate_lift scales it for revenue_lift_*, so the score's
        revenue part is that window's lift / 100. Without a baseline (measurement_window_hours
        0), or with a baseline that sold nothing (revenue_before 0, where _calculate_lift gives
        no lift either), the outcome stays INCONCLUSIVE with score 0: against nothing, every
        sale would read as growth (the rule scores 3 units sold after 0 before 1.00, POSITIVE).
        So does one whose sales changed by no more than chance explains (_calculate_outcome).
        Which window labels an outcome is the caller's choice: the measurement task labels from
        the 7-day window only. Not committed: the caller commits it with the window.
        """
        if outcome.measurement_window_hours <= 0 or not outcome.revenue_before or outcome.revenue_before <= 0:
            score, label = Decimal("0"), OutcomeLabel.INCONCLUSIVE
        else:
            scale = Decimal(window_days * 24) / Decimal(outcome.measurement_window_hours)
            score, label = self._calculate_outcome(
                Decimal(outcome.revenue_before) * scale,
                Decimal(revenue),
                Decimal(outcome.units_sold_before) * scale,
                int(units),
                outcome.price_change_percent,
                scale,
            )
        outcome.outcome_score = score
        outcome.outcome_label = label
        return score, label

    # ──────────────────────────────────────────────
    # QUERY OUTCOMES
    # ──────────────────────────────────────────────

    async def get_outcomes(
        self,
        user_id: UUID,
        product_id: UUID | None = None,
        rule_id: UUID | None = None,
        outcome_label: OutcomeLabel | None = None,
        days: int = 30,
        limit: int = 50,
        offset: int = 0,
    ) -> list[RecommendationOutcome]:
        """List outcomes with filters."""

        cutoff = datetime.now(UTC) - timedelta(days=days)

        stmt = select(RecommendationOutcome).where(
            RecommendationOutcome.user_id == user_id, RecommendationOutcome.created_at >= cutoff, ANSWERED
        )

        if product_id:
            stmt = stmt.where(RecommendationOutcome.product_id == product_id)
        if rule_id:
            stmt = stmt.where(RecommendationOutcome.rule_id == rule_id)
        if outcome_label:
            stmt = stmt.where(RecommendationOutcome.outcome_label == outcome_label)

        stmt = stmt.order_by(RecommendationOutcome.created_at.desc())
        stmt = stmt.offset(offset).limit(limit)

        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    # ──────────────────────────────────────────────
    # SINGLE OUTCOME DETAIL
    # ──────────────────────────────────────────────

    async def get_outcome_by_id(
        self,
        outcome_id: UUID,
        user_id: UUID,
    ) -> RecommendationOutcome | None:
        """Fetch a single outcome by ID, scoped to the requesting user."""
        stmt = select(RecommendationOutcome).where(
            RecommendationOutcome.id == outcome_id,
            RecommendationOutcome.user_id == user_id,
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    # ──────────────────────────────────────────────
    # RECORD MERCHANT DECISION (feedback loop entry point)
    # ──────────────────────────────────────────────

    async def record_merchant_decision(
        self,
        recommendation_id: UUID,
        user_id: UUID,
        merchant_decision: str,
        actual_price_set: Decimal | None = None,
        price_applied_in: dict | None = None,
    ) -> RecommendationOutcome:
        """
        Record a merchant's decision on a recommendation — IMMEDIATELY.

        Called by ApprovalService when a merchant approves, modifies,
        rejects, or auto-applies. Creates the RecommendationOutcome
        record with evidence chain and confidence decomposition.

        Sales data is NOT required. Celery fills 7d/14d/30d windows
        later by querying Shopify/WooCommerce order data.

        For rejections: measurement_status = MEASURED_30D (terminal state,
        nothing to measure, but we track the decision for merchant pattern
        analysis → Strategist guardrail calibration). The merchant's reason
        stays on the recommendation (rejection_reason), where
        get_merchant_rejection_reasons() reads it.

        For accepted/modified/auto_applied: measurement_status =
        DECISION_RECORDED → Celery task picks up and measures at
        7d, 14d, 30d windows, in the stores that price_applied_in names.
        """
        # ── Validate recommendation exists + ownership ──
        recommendation = await self.db.get(PriceRecommendation, recommendation_id)
        if not recommendation:
            raise ValueError("Recommendation not found")
        if recommendation.user_id != user_id:
            raise ValueError("Recommendation not found")

        # ── Guard: don't double-record ──
        stmt = select(RecommendationOutcome).where(RecommendationOutcome.recommendation_id == recommendation_id)
        result = await self.db.execute(stmt)
        existing = result.scalars().first()
        if existing:
            # If awaiting_decision, update it with the decision
            if existing.measurement_status == MeasurementStatus.AWAITING_DECISION.value:
                existing.merchant_decision = merchant_decision
                existing.decided_at = datetime.now(UTC)
                if actual_price_set is not None:
                    existing.actual_price_set = actual_price_set
                existing.price_applied_in = price_applied_in
                existing.measurement_status = (
                    MeasurementStatus.MEASURED_30D.value
                    if merchant_decision == MerchantDecision.REJECTED.value
                    else MeasurementStatus.DECISION_RECORDED.value
                )
                self.db.add(existing)
                await self.db.commit()
                await self.db.refresh(existing)
                return existing
            # Already recorded — return as-is (idempotent)
            return existing

        # ── Get rule info ──
        rule_type = None
        if recommendation.triggered_rule_id:
            rule = await self.db.get(PricingRule, recommendation.triggered_rule_id)
            if rule:
                rule_type = rule.rule_type.value if hasattr(rule.rule_type, "value") else str(rule.rule_type)

        # ── Get product category for cross-merchant intelligence ──
        product_category = None
        if recommendation.product_id:
            product = await self.db.get(Product, recommendation.product_id)
            if product:
                product_category = getattr(product, "category", None)

        outcome = self._outcome_of_decision(
            recommendation, merchant_decision, actual_price_set, rule_type=rule_type, product_category=product_category
        )

        outcome.price_applied_in = price_applied_in
        # In a savepoint: the recommendation can be deleted by now, with its product. The caller then
        # goes on with this session and with what it has loaded.
        async with self.db.begin_nested():
            await self._add(outcome)
        await self.db.commit()
        await self.db.refresh(outcome)

        logger.info(
            f"Recorded merchant decision for rec {recommendation_id}: "
            f"decision={outcome.merchant_decision}, status={outcome.measurement_status}"
        )

        return outcome

    async def record_expired(self) -> None:
        """
        Record the outcomes of the recommendations that ran out before anyone answered them (BUG-925):
        of the EXPIRED ones of the last _EXPIRED_LOOKBACK, those without an outcome. One the merchant
        approved (reviewed_at) and no store took was not left lying: it gets none. An approval that
        was refused before any store was asked, for the price's limits, counts as no answer.

        Commits after each batch, and comes after the commit that expires them: an outcome names a
        pricing rule, and whoever deletes the rule waits for the recommendations with the rule locked.
        A batch that cannot be written is logged and left for the next run.
        """
        missing = await self.db.execute(
            select(PriceRecommendation.id)
            .outerjoin(RecommendationOutcome, RecommendationOutcome.recommendation_id == PriceRecommendation.id)
            .where(
                PriceRecommendation.status == RecommendationStatus.EXPIRED,
                PriceRecommendation.valid_until > datetime.now(UTC) - _EXPIRED_LOOKBACK,
                PriceRecommendation.reviewed_at.is_(None),
                RecommendationOutcome.id.is_(None),
            )
        )
        recommendation_ids = missing.scalars().all()
        for start in range(0, len(recommendation_ids), _EXPIRED_BATCH):
            batch = recommendation_ids[start : start + _EXPIRED_BATCH]
            try:
                await self._add_expired(batch)
                await self.db.commit()
            except Exception as e:
                logger.error(f"No outcome recorded for {len(batch)} expired recommendations: {type(e).__name__}")
                with contextlib.suppress(Exception):
                    await self.db.rollback()

    async def _add_expired(self, recommendation_ids: Sequence[UUID]) -> None:
        """One batch of record_expired(). The rules, the products and the recommendations stay until it is
        committed: a deletion of one waits, and then finds the outcomes."""
        rows = await self.db.execute(
            select(PriceRecommendation.triggered_rule_id, PriceRecommendation.product_id)
            .where(PriceRecommendation.id.in_(recommendation_ids))
            .distinct()
        )
        named = rows.all()
        await keep(self.db, rules=[rule for rule, _ in named], products=[product for _, product in named])
        rows = await self.db.execute(
            select(PriceRecommendation, PricingRule.rule_type, Product.category)
            .join(Product, Product.id == PriceRecommendation.product_id)
            .outerjoin(PricingRule, PricingRule.id == PriceRecommendation.triggered_rule_id)
            .outerjoin(RecommendationOutcome, RecommendationOutcome.recommendation_id == PriceRecommendation.id)
            .where(PriceRecommendation.id.in_(recommendation_ids), RecommendationOutcome.id.is_(None))
            .with_for_update(read=True, key_share=True, of=PriceRecommendation)
            .execution_options(populate_existing=True)  # a rule deleted before keep() has left them
        )
        self.db.add_all(
            self._outcome_of_decision(
                recommendation,
                MerchantDecision.EXPIRED.value,
                rule_type=getattr(rule_type, "value", rule_type),
                product_category=category,
            )
            for recommendation, rule_type, category in rows.all()
        )
        await self.db.flush()

    async def _add(self, outcome: RecommendationOutcome) -> None:
        """Add an outcome to the session. What it names stays until the transaction ends (row_locks.py); a rule that
        was deleted meanwhile leaves it, as a deleted rule leaves the outcomes that are stored."""
        there = await keep(self.db, rules=[outcome.rule_id], products=[outcome.product_id])
        if outcome.rule_id not in there:
            outcome.rule_id = None
        self.db.add(outcome)

    @staticmethod
    def _outcome_of_decision(
        recommendation: PriceRecommendation,
        merchant_decision: str,
        actual_price_set: Decimal | None = None,
        *,
        rule_type: str | None,
        product_category: str | None,
    ) -> RecommendationOutcome:
        """The outcome of a decision, not yet added to the session: no sales, nothing measured."""
        # ── Extract evidence from recommendation.factors ──
        #
        # Two paths:
        #   NEW (post-2026-02-17): PipelineAdapter stores typed evidence at
        #     factors["scout_evidence"]      → ScoutOutput.to_evidence()
        #     factors["analyst_evidence"]     → AnalystOutput.to_evidence()
        #     factors["strategist_evidence"]  → StrategistOutput.to_evidence()
        #
        #   OLD (pre-2026-02-17): Unstructured dicts at
        #     factors["match_details"]        → rule match info
        #     factors["price_impacts"]        → price impact factors
        #     factors["confidence_breakdown"] → confidence components
        #
        # Prefer typed keys, fall back to old keys for backward compat.
        #
        factors = recommendation.factors or {}

        # ── Scout evidence: prefer typed, fall back to match_details ──
        scout_evidence = factors.get("scout_evidence") or factors.get("match_details")

        # ── Analyst evidence: prefer typed, fall back to price_impacts ──
        analyst_evidence = factors.get("analyst_evidence") or factors.get("price_impacts")

        # ── Strategist evidence: prefer typed, fall back to manual build ──
        strategist_evidence = factors.get("strategist_evidence")
        if not strategist_evidence:
            strategist_evidence = {
                "recommended_price": str(recommendation.recommended_price),
                "change_percent": str(recommendation.change_percent),
                "reasoning": recommendation.reasoning or "",
                "requires_approval": recommendation.requires_approval,
            }

        # ── Extract confidence decomposition ──
        # Typed analyst evidence has nested confidence object
        typed_analyst = factors.get("analyst_evidence", {})
        typed_confidence = typed_analyst.get("confidence", {}) if isinstance(typed_analyst, dict) else {}

        # Fallback: old-style confidence_breakdown dict
        cb = factors.get("confidence_breakdown", {})
        cb_components = cb.get("components", {}) if isinstance(cb, dict) else {}

        # Prefer typed → old-style component scores → old-style flat keys
        confidence_elasticity = (
            typed_confidence.get("elasticity")
            or cb_components.get("signal_agreement", {}).get("score")
            or cb.get("elasticity")
        )
        confidence_position = (
            typed_confidence.get("position")
            or cb_components.get("market_stability", {}).get("score")
            or cb.get("competitive_position")
            or cb.get("position")
        )
        confidence_urgency = (
            typed_confidence.get("urgency")
            or cb_components.get("rule_confidence", {}).get("score")
            or cb.get("urgency")
        )
        confidence_data_quality = (
            typed_confidence.get("data_quality")
            or cb_components.get("data_quality", {}).get("score")
            or cb.get("data_quality")
        )

        # ── Extract analyst scoring snapshot ──
        # Typed analyst evidence has these at top level
        sentiment_score_val = typed_analyst.get("sentiment_score") if isinstance(typed_analyst, dict) else None
        competitor_count_val = typed_analyst.get("competitor_count") if isinstance(typed_analyst, dict) else None

        # Fallback: old-style price_impacts dict
        if sentiment_score_val is None:
            pi = factors.get("price_impacts", {})
            sentiment_score_val = pi.get("sentiment_score") if isinstance(pi, dict) else None
        if competitor_count_val is None:
            pi = factors.get("price_impacts", {})
            competitor_count_val = pi.get("competitor_count") if isinstance(pi, dict) else None

        # ── Extract additional fields from typed evidence ──
        # These are available when PipelineAdapter produced the evidence
        elasticity_estimate_val = None
        urgency_score_val = None
        data_completeness_val = None
        competitive_position_index_val = None

        if isinstance(typed_analyst, dict):
            elasticity_obj = typed_analyst.get("elasticity", {})
            if isinstance(elasticity_obj, dict):
                elasticity_estimate_val = elasticity_obj.get("point_estimate")
            urgency_score_val = typed_analyst.get("urgency_score")
            data_completeness_val = typed_analyst.get("data_completeness")
            competitive_position_index_val = typed_analyst.get("competitive_position_index")

        # ── Calculate modification percent ──
        merchant_modification_percent = None
        effective_decision = merchant_decision
        if actual_price_set is not None and recommendation.recommended_price > 0:
            diff = actual_price_set - recommendation.recommended_price
            merchant_modification_percent = float(
                (diff / recommendation.recommended_price * 100).quantize(Decimal("0.01"))
            )
            # Auto-detect: "accepted" but changed price by >1% → "modified"
            if effective_decision == MerchantDecision.ACCEPTED.value and abs(merchant_modification_percent) > 1.0:
                effective_decision = MerchantDecision.MODIFIED.value

        # ── Determine measurement status ──
        measurement_status = (
            MeasurementStatus.DECISION_RECORDED.value
            if effective_decision in APPLIED_DECISIONS
            else MeasurementStatus.MEASURED_30D.value
        )

        effective_price = actual_price_set or recommendation.recommended_price
        now = datetime.now(UTC)

        # Nobody decided: it ran out. The evidence is not copied, it stays on the recommendation.
        if effective_decision == MerchantDecision.EXPIRED.value:
            scout_evidence = analyst_evidence = strategist_evidence = None

        # ── Build outcome record ──
        return RecommendationOutcome(
            user_id=recommendation.user_id,
            recommendation_id=recommendation.id,
            product_id=recommendation.product_id,
            rule_id=recommendation.triggered_rule_id,
            rule_type=rule_type,
            recommendation_source=RecommendationSource.RULE_BASED.value,
            # Price data
            price_before=recommendation.current_price,
            price_after=effective_price,
            price_change_percent=recommendation.change_percent,
            # Sales data: zeros — Celery fills at 7d/14d/30d
            sales_count_before=0,
            units_sold_before=0,
            revenue_before=Decimal("0"),
            avg_daily_sales_before=Decimal("0"),
            sales_count_after=0,
            units_sold_after=0,
            revenue_after=Decimal("0"),
            avg_daily_sales_after=Decimal("0"),
            revenue_change=Decimal("0"),
            revenue_change_percent=None,
            units_change=0,
            units_change_percent=None,
            # Outcome: inconclusive until measurement
            outcome_score=Decimal("0"),
            outcome_label=OutcomeLabel.INCONCLUSIVE,
            original_confidence=recommendation.confidence_score,
            # Confidence decomposition
            confidence_elasticity=confidence_elasticity,
            confidence_position=confidence_position,
            confidence_urgency=confidence_urgency,
            confidence_data_quality=confidence_data_quality,
            # Analyst scoring snapshot (all 6 fields)
            elasticity_estimate=(float(elasticity_estimate_val) if elasticity_estimate_val is not None else None),
            urgency_score=(float(urgency_score_val) if urgency_score_val is not None else None),
            sentiment_score=(float(sentiment_score_val) if sentiment_score_val is not None else None),
            competitive_position_index=(
                float(competitive_position_index_val) if competitive_position_index_val is not None else None
            ),
            competitor_count=(int(competitor_count_val) if competitor_count_val is not None else None),
            data_completeness=(float(data_completeness_val) if data_completeness_val is not None else None),
            # Merchant decision
            merchant_decision=effective_decision,
            actual_price_set=effective_price,
            merchant_modification_percent=merchant_modification_percent,
            decided_at=now,
            # Agent evidence chain
            scout_evidence=(scout_evidence if isinstance(scout_evidence, dict) else None),
            analyst_evidence=(analyst_evidence if isinstance(analyst_evidence, dict) else None),
            strategist_evidence=strategist_evidence,
            # Cross-merchant intelligence
            product_category=product_category,
            store_platform=recommendation.applied_to_platform,
            # Measurement state
            measurement_status=measurement_status,
            # Timestamps
            price_applied_at=recommendation.applied_at or now,
            measurement_window_hours=0,  # Multi-window, not single
            measured_at=now,
        )

    # ──────────────────────────────────────────────
    # RULE PERFORMANCE
    # ──────────────────────────────────────────────

    async def get_rule_performance(self, rule_id: UUID, user_id: UUID, days: int = 90) -> dict:
        """Get performance statistics for a specific rule."""

        rule = await self.db.get(PricingRule, rule_id)
        if not rule or rule.user_id != user_id:
            raise ValueError("Rule not found")

        cutoff = datetime.now(UTC) - timedelta(days=days)

        stmt = select(RecommendationOutcome).where(
            RecommendationOutcome.rule_id == rule_id, RecommendationOutcome.created_at >= cutoff, ANSWERED
        )
        result = await self.db.execute(stmt)
        outcomes = list(result.scalars().all())

        if not outcomes:
            return {
                "rule_id": rule_id,
                "rule_name": rule.name,
                "rule_type": rule.rule_type.value if hasattr(rule.rule_type, "value") else str(rule.rule_type),
                "total_outcomes": 0,
                "positive_outcomes": 0,
                "negative_outcomes": 0,
                "neutral_outcomes": 0,
                "success_rate": Decimal("0"),
                "avg_outcome_score": Decimal("0"),
                "avg_revenue_change_percent": None,
                "total_revenue_impact": None,
                "avg_confidence": Decimal("0"),
                "confidence_accuracy_correlation": None,
            }

        positive = sum(1 for o in outcomes if o.outcome_label == OutcomeLabel.POSITIVE)
        negative = sum(1 for o in outcomes if o.outcome_label == OutcomeLabel.NEGATIVE)
        neutral = sum(1 for o in outcomes if o.outcome_label == OutcomeLabel.NEUTRAL)

        total = len(outcomes)
        conclusive = _conclusive(outcomes)

        currency_of = await product_currencies(self.db, {o.product_id for o in outcomes})
        total_revenue_impact, avg_revenue_change = _revenue_figures(outcomes, currency_of)

        avg_confidence = (sum(o.original_confidence for o in outcomes) / total).quantize(Decimal("0.01"))

        # Calculate confidence correlation
        confidence_correlation = None
        lifts = [o.revenue_lift_7d for o in outcomes if o.revenue_lift_7d is not None]
        if len(lifts) >= 5:
            conf_values = [float(o.original_confidence) for o in outcomes if o.revenue_lift_7d is not None]
            confidence_correlation = pearson_r(conf_values, lifts)
            if confidence_correlation is not None:
                confidence_correlation = round(confidence_correlation, 4)

        return {
            "rule_id": rule_id,
            "rule_name": rule.name,
            "rule_type": rule.rule_type.value if hasattr(rule.rule_type, "value") else str(rule.rule_type),
            "total_outcomes": total,
            "positive_outcomes": positive,
            "negative_outcomes": negative,
            "neutral_outcomes": neutral,
            "success_rate": _success_rate(conclusive),
            "avg_outcome_score": _average_score(conclusive),
            "avg_revenue_change_percent": avg_revenue_change,
            "total_revenue_impact": total_revenue_impact,
            "avg_confidence": avg_confidence,
            "confidence_accuracy_correlation": confidence_correlation,
        }

    # ──────────────────────────────────────────────
    # ACCURACY STATS
    # ──────────────────────────────────────────────

    async def get_accuracy_stats(self, user_id: UUID, days: int = 30) -> dict:
        """Get overall accuracy statistics."""

        cutoff = datetime.now(UTC) - timedelta(days=days)

        stmt = select(RecommendationOutcome).where(
            RecommendationOutcome.user_id == user_id, RecommendationOutcome.created_at >= cutoff, ANSWERED
        )
        result = await self.db.execute(stmt)
        outcomes = list(result.scalars().all())

        if not outcomes:
            return {
                "period_days": days,
                "total_outcomes": 0,
                "positive_count": 0,
                "negative_count": 0,
                "neutral_count": 0,
                "inconclusive_count": 0,
                "overall_success_rate": Decimal("0"),
                "avg_outcome_score": Decimal("0"),
                "total_revenue_impact": None,
                "avg_revenue_change_percent": None,
                "by_rule_type": {},
                "top_performing_rules": [],
                "worst_performing_rules": [],
            }

        positive = sum(1 for o in outcomes if o.outcome_label == OutcomeLabel.POSITIVE)
        negative = sum(1 for o in outcomes if o.outcome_label == OutcomeLabel.NEGATIVE)
        neutral = sum(1 for o in outcomes if o.outcome_label == OutcomeLabel.NEUTRAL)
        total = len(outcomes)
        conclusive = _conclusive(outcomes)

        currency_of = await product_currencies(self.db, {o.product_id for o in outcomes})
        total_revenue_impact, avg_revenue_change = _revenue_figures(outcomes, currency_of)

        of_type: dict[str, list[RecommendationOutcome]] = {}
        for o in outcomes:
            of_type.setdefault(o.rule_type or "unknown", []).append(o)
        by_rule_type = {
            rule_type: {
                "count": len(its),
                "positive": sum(1 for o in its if o.outcome_label == OutcomeLabel.POSITIVE),
                "inconclusive": len(its) - len(_conclusive(its)),
                "revenue_impact": float(_revenue_figures(its, currency_of)[0] or 0),
                "success_rate": float(_success_rate(_conclusive(its))),
            }
            for rule_type, its in of_type.items()
        }

        # A rule without a conclusive outcome has no average: it is in neither list
        of_rule: dict[UUID, list[RecommendationOutcome]] = {}
        for o in conclusive:
            if o.rule_id:
                of_rule.setdefault(o.rule_id, []).append(o)

        # Batch-fetch all referenced rules in a single query
        rule_ids = list(of_rule)
        rule_name_map: dict = {}
        if rule_ids:
            result = await self.db.execute(select(PricingRule.id, PricingRule.name).where(PricingRule.id.in_(rule_ids)))
            rule_name_map = {row[0]: row[1] for row in result.all()}

        rule_averages: list[dict] = []
        for rule_id, its in of_rule.items():
            rule_averages.append(
                {
                    "rule_id": str(rule_id),
                    "rule_name": rule_name_map.get(rule_id, "Unknown"),
                    "rule_type": its[0].rule_type,
                    "avg_score": float(_average_score(its)),
                    "outcome_count": len(its),
                }
            )

        rule_averages.sort(key=lambda x: x["avg_score"], reverse=True)

        return {
            "period_days": days,
            "total_outcomes": total,
            "positive_count": positive,
            "negative_count": negative,
            "neutral_count": neutral,
            "inconclusive_count": total - len(conclusive),
            "overall_success_rate": _success_rate(conclusive),
            "avg_outcome_score": _average_score(conclusive),
            "total_revenue_impact": total_revenue_impact,
            "avg_revenue_change_percent": avg_revenue_change,
            "by_rule_type": by_rule_type,
            "top_performing_rules": rule_averages[:5],
            "worst_performing_rules": rule_averages[-5:][::-1] if len(rule_averages) > 5 else [],
        }

    # ──────────────────────────────────────────────
    # HISTORICAL ACCURACY (used by confidence calculator)
    # ──────────────────────────────────────────────

    async def get_historical_accuracy_for_rule_type(self, user_id: UUID, rule_type: str, days: int = 90) -> Decimal:
        """
        Get historical success rate for a rule type (used by confidence calculator).

        Asked for every recommendation a rule makes, so the database counts: the outcomes hold
        their evidence, and there are more of them every month (BUG-908).
        """

        cutoff = datetime.now(UTC) - timedelta(days=days)

        stmt = select(
            func.count(),
            func.count(case((RecommendationOutcome.outcome_label == OutcomeLabel.POSITIVE, 1))),
        ).where(
            RecommendationOutcome.user_id == user_id,
            RecommendationOutcome.rule_type == rule_type,
            RecommendationOutcome.created_at >= cutoff,
            RecommendationOutcome.outcome_label != OutcomeLabel.INCONCLUSIVE,
        )
        labelled, positive = (await self.db.execute(stmt)).one()

        if labelled < 5:
            return Decimal("0.5")

        return (Decimal(positive) / labelled).quantize(Decimal("0.01"))


# ──────────────────────────────────────────────
# RATES AND AVERAGES
#
# Of the outcomes that have a result. One that was rejected, is not measured yet or had too few
# sales is INCONCLUSIVE, with the score 0: until 2026-12-29 (BUG-1099) it lowered a rule's success
# rate like a failure, and drew every average towards 0.
# ──────────────────────────────────────────────


def _conclusive(outcomes: Sequence[RecommendationOutcome]) -> list[RecommendationOutcome]:
    return [o for o in outcomes if o.outcome_label != OutcomeLabel.INCONCLUSIVE]


def _success_rate(conclusive: Sequence[RecommendationOutcome]) -> Decimal:
    """Percent. 0 without any: the counts beside it tell that from "none succeeded"."""
    if not conclusive:
        return Decimal("0")
    positive = sum(1 for o in conclusive if o.outcome_label == OutcomeLabel.POSITIVE)
    return (Decimal(positive) * 100 / len(conclusive)).quantize(Decimal("0.01"))


def _average_score(conclusive: Sequence[RecommendationOutcome]) -> Decimal:
    if not conclusive:
        return Decimal("0")
    return (sum(o.outcome_score for o in conclusive) / len(conclusive)).quantize(Decimal("0.01"))


def _revenue_figures(
    outcomes: Sequence[RecommendationOutcome], currency_of: Mapping[UUID, str]
) -> tuple[Decimal | None, Decimal | None]:
    """
    (what the revenue changed by in all, the average change in percent): the 7 days after each price
    change beside the 7 days before it. None each while none is measured; no percent of a revenue of 0,
    and no sum of products that sell in different currencies (currency_of, where it is known; BUG-1164).

    A product's sales count once: a change within 7 days of the last one counted is left out, for a
    price may change every day. Those sales are what the measurement task writes. The sum read
    revenue_change, which only record_outcome writes, for a recommendation that no apply has recorded:
    it was 0.00 whatever was measured (BUG-1158). A change recorded by hand is added as it is.
    """
    changes: list[tuple[UUID, Decimal, Decimal | None]] = []
    counted_until: dict[UUID, datetime] = {}
    for o in sorted(outcomes, key=lambda o: o.price_applied_at):
        if o.revenue_7d_after is None or o.measurement_window_hours <= 0:
            if o.revenue_change or o.revenue_change_percent is not None:  # recorded by hand
                changes.append((o.product_id, o.revenue_change, o.revenue_change_percent))
        elif o.product_id not in counted_until or o.price_applied_at >= counted_until[o.product_id]:
            counted_until[o.product_id] = o.price_applied_at + timedelta(days=7)
            before = o.revenue_before * 7 * 24 / o.measurement_window_hours
            change = o.revenue_7d_after - before
            changes.append((o.product_id, change, change / before * 100 if before > 0 else None))
    percents = [percent for _, _, percent in changes if percent is not None]
    currencies = {currency_of.get(product_id) for product_id, _, _ in changes} - {None}
    cent = Decimal("0.01")
    return (
        sum(money for _, money, _ in changes).quantize(cent) if changes and len(currencies) < 2 else None,
        (sum(percents) / len(percents)).quantize(cent) if percents else None,
    )


# ──────────────────────────────────────────────
# SHARED UTILITY (used by this module + sibling modules)
# ──────────────────────────────────────────────


def pearson_r(x: list[float], y: list[float]) -> float | None:
    """Calculate Pearson correlation coefficient.

    Shared across outcome modules. Import as:
        from services.pricing.outcome_service import pearson_r
    """
    n = len(x)
    if n < 2:
        return None

    mean_x = sum(x) / n
    mean_y = sum(y) / n

    numerator = sum((xi - mean_x) * (yi - mean_y) for xi, yi in zip(x, y))
    denom_x = sqrt(sum((xi - mean_x) ** 2 for xi in x))
    denom_y = sqrt(sum((yi - mean_y) ** 2 for yi in y))

    if denom_x == 0 or denom_y == 0:
        return None

    return numerator / (denom_x * denom_y)
