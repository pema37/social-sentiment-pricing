# backend/tests/test_recommendation_service.py
"""
Comprehensive tests for RecommendationService — the orchestration layer
that generates price recommendations from rules, signals, and competitor data.

Heavy mocking required: this service composes 6+ sub-services and hits the DB.

Tests cover:
- __init__ wiring of sub-services
- generate_recommendation full flow (8-step pipeline)
- _has_pending_recommendation DB query
- _create_rule_based_recommendation calculation + persistence
- _try_auto_apply auto-approval path
- get_pending_recommendations query with filters
- Edge cases: no rule match, pending exists, no price change, auto-apply failure
- Intelligence Environment layer: _try_ie_recommendation + price/confidence override

Total: ~65 tests
"""

import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, call, patch
from uuid import uuid4

# === Import isolation ===
# The real models, as in test_signal_processor.py: with stand-ins for them, the services these tests load first kept
# those for the files after this one (until 2026-12-30: six failures in test_rule_evaluator.py, and one here).
import models  # noqa: F401

if "db.session" not in sys.modules:
    sys.modules["db.session"] = MagicMock()

import pytest

from services.pricing.rule_evaluator import MarketSignals

# ============================================================
# Helpers
# ============================================================

USER_ID = uuid4()
PRODUCT_ID = uuid4()
RULE_ID = uuid4()
REC_ID = uuid4()


class _Savepoint:
    """`async with db.begin_nested():` stand-in: counts the blocks and how each ended."""

    def __init__(self):
        self.entered = 0
        self.exits = []

    async def __aenter__(self):
        self.entered += 1
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.exits.append(exc_type)
        return False  # an error leaves the block, as SQLAlchemy's does


def make_mock_db():
    """Create a mock AsyncSession with common async methods."""
    db = AsyncMock()
    db.refresh = AsyncMock()
    # No rows: the total change (BUG-923) then counts from the product's current price.
    no_rows = MagicMock()
    no_rows.scalars.return_value.first.return_value = None
    db.execute = AsyncMock(return_value=no_rows)
    db.add = MagicMock()
    db.commit = AsyncMock()
    # The confidence reads run in a SAVEPOINT (BUG-325)
    db.savepoint = _Savepoint()
    db.begin_nested = MagicMock(return_value=db.savepoint)
    return db


def make_confidence_result(confidence=0.8, breakdown=None, manual_review=None, shadow=None):
    """
    ConfidenceCalculator.evaluate() result stand-in (BUG-325): the confidence in force, its
    breakdown, the manual-review marker of a volatile market, the shadow-mode record.
    """
    result = MagicMock()
    result.overall = confidence
    result.breakdown.return_value = {"breakdown": True} if breakdown is None else breakdown
    result.manual_review.return_value = manual_review
    result.shadow.return_value = shadow
    return result


# The merchant's minimum margin, which bounds every price (tests/test_min_margin.py).
MARGIN = Decimal("10.00")


def make_mock_product(
    id=None,
    current_price=Decimal("100.00"),
    base_price=Decimal("80.00"),
    min_price=None,
    max_price=None,
):
    product = MagicMock()
    product.id = id or PRODUCT_ID
    product.current_price = current_price
    product.base_price = base_price
    product.min_price = min_price
    product.max_price = max_price
    product.cost = None
    return product


def make_mock_rule(id=None, rule_type_value="sentiment"):
    rule = MagicMock()
    rule.id = id or RULE_ID
    rule.rule_type = MagicMock()
    rule.rule_type.value = rule_type_value
    rule.last_triggered_at = None
    return rule


def make_mock_recommendation(
    id=None,
    status=None,
    requires_approval=False,
    valid_until=None,
):
    rec = MagicMock()
    rec.id = id or REC_ID
    rec.status = status
    rec.requires_approval = requires_approval
    rec.valid_until = valid_until or (datetime.now(UTC) + timedelta(hours=24))
    return rec


def make_mock_settings(
    auto_approve_enabled=True,
    recommendation_valid_hours=24,
):
    settings = MagicMock()
    settings.auto_approve_enabled = auto_approve_enabled
    settings.recommendation_valid_hours = recommendation_valid_hours
    settings.min_margin_percent = MARGIN
    return settings


def make_ie_result(status="success", suggested_price=120.0, calibrated_confidence=0.91):
    """A real IERecommendation, shaped like IEOrchestrator.generate_recommendation() output."""
    from services.scoring.ie_orchestrator import (
        CalibrationAdjustment,
        ComponentTiming,
        ExperimentContext,
        IERecommendation,
        IEStatus,
    )

    return IERecommendation(
        recommendation_id="ie-rec-1",
        product_id=str(PRODUCT_ID),
        merchant_id=str(USER_ID),
        category_id="electronics",
        timestamp=datetime.now(UTC),
        current_price=100.0,
        suggested_price=suggested_price,
        change_pct=round(suggested_price - 100.0, 2),
        direction="increase" if suggested_price > 100.0 else "decrease",
        raw_confidence=0.75,
        calibrated_confidence=calibrated_confidence,
        confidence_decomposition={},
        scoring_evidence={},
        experiment=ExperimentContext(
            strategy_name="aggressive",
            arm_index=2,
            is_exploration=True,
            magnitude_multiplier=1.0,
            guardrail_overrides={},
            weight_overrides={},
        ),
        calibration=CalibrationAdjustment(
            raw_confidence=0.75,
            calibrated_confidence=calibrated_confidence,
            calibration_method="isotonic",
            sample_count=40,
            is_reliable=True,
        ),
        category_context=None,
        status=IEStatus(status),
        timings=[ComponentTiming(component="scoring_engine", duration_ms=1.5, success=True)],
        total_duration_ms=3.2,
        pipeline_version="ie-test",
        warnings=["Context injection failed; scoring without historical context"],
        ie_enabled=True,
    )


# ── Column mock for comparison operators ──
class _ColumnMock:
    def __lt__(self, other):
        return MagicMock()

    def __le__(self, other):
        return MagicMock()

    def __gt__(self, other):
        return MagicMock()

    def __ge__(self, other):
        return MagicMock()

    def __eq__(self, other):
        return MagicMock()

    def __ne__(self, other):
        return MagicMock()

    def __hash__(self):
        return id(self)

    def desc(self):
        return MagicMock()

    def asc(self):
        return MagicMock()


class _FakePriceRecommendation:
    id = _ColumnMock()
    product_id = _ColumnMock()
    user_id = _ColumnMock()
    status = _ColumnMock()
    valid_until = _ColumnMock()
    created_at = _ColumnMock()
    updated_at = _ColumnMock()

    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


# We need to patch at the module level where the imports happen
SERVICE_PATH = "services.pricing.recommendation_service"


# ============================================================
# 1. Initialization
# ============================================================


class TestRecommendationServiceInit:
    """Tests for __init__ and sub-service wiring."""

    @patch(f"{SERVICE_PATH}.CompetitorFallbackService")
    @patch(f"{SERVICE_PATH}.SettingsService")
    @patch(f"{SERVICE_PATH}.PriceSyncService")
    @patch(f"{SERVICE_PATH}.ConfidenceCalculator")
    @patch(f"{SERVICE_PATH}.SignalProcessor")
    @patch(f"{SERVICE_PATH}.RuleEvaluator")
    def test_creates_rule_evaluator(self, MockRule, MockSignal, MockConf, MockSync, MockSettings, MockFallback):
        from services.pricing.recommendation_service import RecommendationService

        db = make_mock_db()
        RecommendationService(db)
        MockRule.assert_called_once_with(db)

    @patch(f"{SERVICE_PATH}.CompetitorFallbackService")
    @patch(f"{SERVICE_PATH}.SettingsService")
    @patch(f"{SERVICE_PATH}.PriceSyncService")
    @patch(f"{SERVICE_PATH}.ConfidenceCalculator")
    @patch(f"{SERVICE_PATH}.SignalProcessor")
    @patch(f"{SERVICE_PATH}.RuleEvaluator")
    def test_creates_signal_processor(self, MockRule, MockSignal, MockConf, MockSync, MockSettings, MockFallback):
        from services.pricing.recommendation_service import RecommendationService

        db = make_mock_db()
        RecommendationService(db)
        MockSignal.assert_called_once_with(db)

    @patch(f"{SERVICE_PATH}.CompetitorFallbackService")
    @patch(f"{SERVICE_PATH}.SettingsService")
    @patch(f"{SERVICE_PATH}.PriceSyncService")
    @patch(f"{SERVICE_PATH}.ConfidenceCalculator")
    @patch(f"{SERVICE_PATH}.SignalProcessor")
    @patch(f"{SERVICE_PATH}.RuleEvaluator")
    def test_creates_confidence_calculator_with_db(
        self, MockRule, MockSignal, MockConf, MockSync, MockSettings, MockFallback
    ):
        """BUG-325: given the session (it had none: history and stability were always 0.5)."""
        from services.pricing.recommendation_service import RecommendationService

        db = make_mock_db()
        RecommendationService(db)
        MockConf.assert_called_once_with(db)

    @patch(f"{SERVICE_PATH}.CompetitorFallbackService")
    @patch(f"{SERVICE_PATH}.SettingsService")
    @patch(f"{SERVICE_PATH}.PriceSyncService")
    @patch(f"{SERVICE_PATH}.ConfidenceCalculator")
    @patch(f"{SERVICE_PATH}.SignalProcessor")
    @patch(f"{SERVICE_PATH}.RuleEvaluator")
    def test_creates_price_sync(self, MockRule, MockSignal, MockConf, MockSync, MockSettings, MockFallback):
        from services.pricing.recommendation_service import RecommendationService

        db = make_mock_db()
        RecommendationService(db)
        MockSync.assert_called_once_with(db)

    @patch(f"{SERVICE_PATH}.CompetitorFallbackService")
    @patch(f"{SERVICE_PATH}.SettingsService")
    @patch(f"{SERVICE_PATH}.PriceSyncService")
    @patch(f"{SERVICE_PATH}.ConfidenceCalculator")
    @patch(f"{SERVICE_PATH}.SignalProcessor")
    @patch(f"{SERVICE_PATH}.RuleEvaluator")
    def test_creates_settings_service(self, MockRule, MockSignal, MockConf, MockSync, MockSettings, MockFallback):
        from services.pricing.recommendation_service import RecommendationService

        db = make_mock_db()
        RecommendationService(db)
        MockSettings.assert_called_once_with(db)

    @patch(f"{SERVICE_PATH}.CompetitorFallbackService")
    @patch(f"{SERVICE_PATH}.SettingsService")
    @patch(f"{SERVICE_PATH}.PriceSyncService")
    @patch(f"{SERVICE_PATH}.ConfidenceCalculator")
    @patch(f"{SERVICE_PATH}.SignalProcessor")
    @patch(f"{SERVICE_PATH}.RuleEvaluator")
    def test_creates_competitor_fallback(self, MockRule, MockSignal, MockConf, MockSync, MockSettings, MockFallback):
        from services.pricing.recommendation_service import RecommendationService

        db = make_mock_db()
        RecommendationService(db)
        MockFallback.assert_called_once_with(db)

    @patch(f"{SERVICE_PATH}.CompetitorFallbackService")
    @patch(f"{SERVICE_PATH}.SettingsService")
    @patch(f"{SERVICE_PATH}.PriceSyncService")
    @patch(f"{SERVICE_PATH}.ConfidenceCalculator")
    @patch(f"{SERVICE_PATH}.SignalProcessor")
    @patch(f"{SERVICE_PATH}.RuleEvaluator")
    def test_stores_db_reference(self, MockRule, MockSignal, MockConf, MockSync, MockSettings, MockFallback):
        from services.pricing.recommendation_service import RecommendationService

        db = make_mock_db()
        svc = RecommendationService(db)
        assert svc.db is db


# ============================================================
# 2. generate_recommendation — Full Flow
# ============================================================


class TestGenerateRecommendation:
    """Tests for the main 8-step generate_recommendation pipeline."""

    def _build_service(self):
        """Create a RecommendationService with all sub-services mocked."""
        db = make_mock_db()

        with (
            patch(f"{SERVICE_PATH}.RuleEvaluator"),
            patch(f"{SERVICE_PATH}.SignalProcessor"),
            patch(f"{SERVICE_PATH}.ConfidenceCalculator"),
            patch(f"{SERVICE_PATH}.PriceSyncService"),
            patch(f"{SERVICE_PATH}.SettingsService"),
            patch(f"{SERVICE_PATH}.CompetitorFallbackService"),
        ):
            from services.pricing.recommendation_service import RecommendationService

            svc = RecommendationService(db)

        # Configure defaults
        svc.price_sync.sync_product_price = AsyncMock(return_value=False)
        svc.signal_processor.gather_signals = AsyncMock(return_value={"sentiment": 0.5})
        svc.rule_evaluator.find_matching_rule = AsyncMock(return_value=None)
        svc.competitor_fallback.generate = AsyncMock(return_value=None)
        # The global cooldown holds nothing back (review C1/C-M1/E2, tests/test_r3b_guards_cooldown.py)
        svc._held_back_by_cooldown = AsyncMock(return_value=None)

        return svc, db

    @pytest.mark.asyncio
    async def test_refreshes_product_from_db(self):
        svc, db = self._build_service()
        product = make_mock_product()
        # Mock _has_pending to avoid select(MagicMock) hitting SQLAlchemy
        svc._has_pending_recommendation = AsyncMock(return_value=True)

        await svc.generate_recommendation(product, USER_ID)
        db.refresh.assert_awaited_with(product)

    @pytest.mark.asyncio
    async def test_syncs_live_price(self):
        svc, _db = self._build_service()
        product = make_mock_product()
        svc._has_pending_recommendation = AsyncMock(return_value=True)

        await svc.generate_recommendation(product, USER_ID)
        svc.price_sync.sync_product_price.assert_awaited_once_with(product, USER_ID)

    @pytest.mark.asyncio
    async def test_returns_none_if_pending_exists(self):
        svc, _db = self._build_service()
        product = make_mock_product()
        svc._has_pending_recommendation = AsyncMock(return_value=True)

        result = await svc.generate_recommendation(product, USER_ID)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_inside_the_global_cooldown(self):
        """Review C1/C-M1/E2 (2026-12-16): a scheduled generation inside the merchant's global
        cooldown stops before the signals (tests/test_r3b_guards_cooldown.py)."""
        svc, _db = self._build_service()
        product = make_mock_product()
        svc._has_pending_recommendation = AsyncMock(return_value=False)
        svc._held_back_by_cooldown = AsyncMock(return_value="the merchant rejected a recommendation for it")

        assert await svc.generate_recommendation(product, USER_ID) is None
        svc._held_back_by_cooldown.assert_awaited_once_with(product.id, USER_ID)
        svc.signal_processor.gather_signals.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_generation_the_merchant_asked_for_is_not_held_back_by_the_cooldown(self):
        svc, _db = self._build_service()
        product = make_mock_product()
        svc._has_pending_recommendation = AsyncMock(return_value=False)
        svc._held_back_by_cooldown = AsyncMock(return_value="held back")

        await svc.generate_recommendation(product, USER_ID, requested_by_merchant=True)

        svc._held_back_by_cooldown.assert_not_awaited()
        svc.signal_processor.gather_signals.assert_awaited_once_with(product)

    @pytest.mark.asyncio
    async def test_gathers_signals(self):
        svc, _db = self._build_service()
        product = make_mock_product()
        svc._has_pending_recommendation = AsyncMock(return_value=False)

        await svc.generate_recommendation(product, USER_ID)
        svc.signal_processor.gather_signals.assert_awaited_once_with(product)

    @pytest.mark.asyncio
    async def test_finds_matching_rule(self):
        svc, _db = self._build_service()
        product = make_mock_product()
        signals = MarketSignals(sentiment_score=Decimal("0.5"))
        svc._has_pending_recommendation = AsyncMock(return_value=False)
        svc.signal_processor.gather_signals = AsyncMock(return_value=signals)

        await svc.generate_recommendation(product, USER_ID)
        svc.rule_evaluator.find_matching_rule.assert_awaited_once_with(product, USER_ID, signals)

    @pytest.mark.asyncio
    async def test_falls_back_to_competitor_when_no_rule(self):
        svc, _db = self._build_service()
        product = make_mock_product()
        signals = MarketSignals(sentiment_score=Decimal("0.5"))
        svc._has_pending_recommendation = AsyncMock(return_value=False)
        svc.signal_processor.gather_signals = AsyncMock(return_value=signals)
        svc.rule_evaluator.find_matching_rule = AsyncMock(return_value=None)

        await svc.generate_recommendation(product, USER_ID)
        svc.competitor_fallback.generate.assert_awaited_once_with(product, USER_ID, signals, apply_automatically=True)

    @pytest.mark.asyncio
    async def test_falls_back_when_rule_is_none_tuple(self):
        """Rule evaluator returns (None, details) → fallback."""
        svc, _db = self._build_service()
        product = make_mock_product()
        svc._has_pending_recommendation = AsyncMock(return_value=False)
        svc.rule_evaluator.find_matching_rule = AsyncMock(return_value=(None, {}))

        await svc.generate_recommendation(product, USER_ID)
        svc.competitor_fallback.generate.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_creates_rule_based_recommendation_when_rule_found(self):
        """When a rule matches, delegates to _create_rule_based_recommendation."""
        svc, _db = self._build_service()
        product = make_mock_product()
        rule = make_mock_rule()
        match_details = {"trigger": "sentiment_threshold"}
        signals = MarketSignals(sentiment_score=Decimal("0.5"))
        svc._has_pending_recommendation = AsyncMock(return_value=False)
        svc.signal_processor.gather_signals = AsyncMock(return_value=signals)
        svc.rule_evaluator.find_matching_rule = AsyncMock(return_value=(rule, match_details))

        # Mock the internal method to isolate this test
        svc._create_rule_based_recommendation = AsyncMock(return_value=make_mock_recommendation())

        await svc.generate_recommendation(product, USER_ID)
        svc._create_rule_based_recommendation.assert_awaited_once_with(
            product, USER_ID, rule, match_details, signals, apply_automatically=True
        )


# ============================================================
# 3. _has_pending_recommendation
# ============================================================


@patch(f"{SERVICE_PATH}.PriceRecommendation", _FakePriceRecommendation)
class TestHasPendingRecommendation:
    """Tests for the pending recommendation check."""

    def _build_service(self):
        db = make_mock_db()
        with (
            patch(f"{SERVICE_PATH}.RuleEvaluator"),
            patch(f"{SERVICE_PATH}.SignalProcessor"),
            patch(f"{SERVICE_PATH}.ConfidenceCalculator"),
            patch(f"{SERVICE_PATH}.PriceSyncService"),
            patch(f"{SERVICE_PATH}.SettingsService"),
            patch(f"{SERVICE_PATH}.CompetitorFallbackService"),
        ):
            from services.pricing.recommendation_service import RecommendationService

            svc = RecommendationService(db)
        return svc, db

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_returns_true_when_pending_exists(self, mock_select):
        svc, db = self._build_service()
        mock_select.return_value.where.return_value.where.return_value.where.return_value.where.return_value = (
            MagicMock()
        )
        mock_result = MagicMock()
        mock_result.scalars.return_value.first.return_value = make_mock_recommendation()
        db.execute.return_value = mock_result

        assert await svc._has_pending_recommendation(PRODUCT_ID, USER_ID) is True

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_returns_false_when_no_pending(self, mock_select):
        svc, db = self._build_service()
        mock_select.return_value.where.return_value.where.return_value.where.return_value.where.return_value = (
            MagicMock()
        )
        mock_result = MagicMock()
        mock_result.scalars.return_value.first.return_value = None
        db.execute.return_value = mock_result

        assert await svc._has_pending_recommendation(PRODUCT_ID, USER_ID) is False

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_queries_database(self, mock_select):
        svc, db = self._build_service()
        mock_select.return_value.where.return_value.where.return_value.where.return_value.where.return_value = (
            MagicMock()
        )
        mock_result = MagicMock()
        mock_result.scalars.return_value.first.return_value = None
        db.execute.return_value = mock_result

        await svc._has_pending_recommendation(PRODUCT_ID, USER_ID)
        db.execute.assert_awaited_once()


# ============================================================
# 4. _create_rule_based_recommendation
# ============================================================


class TestCreateRuleBasedRecommendation:
    """Tests for rule-based recommendation creation."""

    def _build_service(self):
        db = make_mock_db()
        with (
            patch(f"{SERVICE_PATH}.RuleEvaluator"),
            patch(f"{SERVICE_PATH}.SignalProcessor"),
            patch(f"{SERVICE_PATH}.ConfidenceCalculator"),
            patch(f"{SERVICE_PATH}.PriceSyncService"),
            patch(f"{SERVICE_PATH}.SettingsService"),
            patch(f"{SERVICE_PATH}.CompetitorFallbackService"),
        ):
            from services.pricing.recommendation_service import RecommendationService

            svc = RecommendationService(db)
        return svc, db

    def _configure_service(self, svc, new_price=Decimal("110.00"), confidence=0.8):
        """Configure sub-service mocks for a standard recommendation flow."""
        svc.signal_processor.calculate_price_impact = MagicMock(return_value={"impact": 0.1})
        # One evaluation gives the confidence and its breakdown (BUG-325; coroutines since BUG-197)
        svc.confidence_calculator.evaluate = AsyncMock(return_value=make_confidence_result(confidence))
        svc.settings_service.get_or_create = AsyncMock(return_value=make_mock_settings())
        svc.settings_service.check_requires_approval = MagicMock(return_value=False)
        # These tests cover the rule-based path. The Intelligence Environment layer and the
        # post-commit auto-apply are separate collaborators (TestIntelligenceEnvironment, TestAutoApply);
        # left unmocked they would run the real IE orchestrator / ApprovalService against the mock session.
        svc._try_ie_recommendation = AsyncMock(return_value=None)
        svc._try_auto_apply = AsyncMock()
        return svc

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_returns_none_when_no_price_change(self, MockRec, MockCalc, MockBound, MockReason):
        svc, _db = self._build_service()
        product = make_mock_product(current_price=Decimal("100.00"))
        rule = make_mock_rule()

        MockCalc.calculate_new_price.return_value = Decimal("100.00")  # same as current

        result = await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals())
        assert result is None

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_returns_none_when_price_is_none(self, MockRec, MockCalc, MockBound, MockReason):
        svc, _db = self._build_service()
        product = make_mock_product()
        rule = make_mock_rule()

        MockCalc.calculate_new_price.return_value = None

        result = await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals())
        assert result is None

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_applies_boundaries(self, MockRec, MockCalc, MockBound, MockReason):
        svc, _db = self._build_service()
        svc = self._configure_service(svc)
        product = make_mock_product()
        rule = make_mock_rule()

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        MockBound.apply_boundaries.return_value = Decimal("108.00")
        MockBound.calculate_change_percent.return_value = Decimal("8.0")
        MockReason.generate.return_value = "Test reasoning"

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals())
        MockBound.apply_boundaries.assert_called_once_with(Decimal("110.00"), product, rule, MARGIN)

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_calculates_confidence(self, MockRec, MockCalc, MockBound, MockReason):
        svc, _db = self._build_service()
        svc = self._configure_service(svc, confidence=0.85)
        product = make_mock_product()
        rule = make_mock_rule()
        signals = MarketSignals(sentiment_score=Decimal("0.5"))

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        MockBound.apply_boundaries.return_value = Decimal("110.00")
        MockBound.calculate_change_percent.return_value = Decimal("10.0")
        MockReason.generate.return_value = "Test"

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, signals)
        # The coroutine is awaited and its result (not the coroutine object) is stored. BUG-325:
        # evaluated for the merchant and the product, on the session, in a SAVEPOINT.
        svc.confidence_calculator.evaluate.assert_awaited_once_with(
            signals, {"impact": 0.1}, "sentiment", user_id=USER_ID, product_id=PRODUCT_ID
        )
        assert MockRec.call_args.kwargs["confidence_score"] == 0.85
        # The second one is for the limit on the total change (BUG-923).
        assert (_db.savepoint.entered, _db.savepoint.exits) == (2, [None, None])

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_stores_confidence_breakdown(self, MockRec, MockCalc, MockBound, MockReason):
        svc, _db = self._build_service()
        svc = self._configure_service(svc)
        product = make_mock_product()
        rule = make_mock_rule()
        signals = MarketSignals(sentiment_score=Decimal("0.5"))

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        MockBound.apply_boundaries.return_value = Decimal("110.00")
        MockBound.calculate_change_percent.return_value = Decimal("10.0")
        MockReason.generate.return_value = "Test"

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, signals)
        # The breakdown of the same evaluation (BUG-325: it was a second, separate computation)
        svc.confidence_calculator.evaluate.assert_awaited_once()
        assert MockRec.call_args.kwargs["factors"]["confidence_breakdown"] == {"breakdown": True}

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_generates_reasoning(self, MockRec, MockCalc, MockBound, MockReason):
        svc, _db = self._build_service()
        svc = self._configure_service(svc)
        product = make_mock_product()
        rule = make_mock_rule()

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        MockBound.apply_boundaries.return_value = Decimal("110.00")
        MockBound.calculate_change_percent.return_value = Decimal("10.0")
        MockReason.generate.return_value = "Price increase due to positive sentiment"

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals())
        MockReason.generate.assert_called_once()

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_commits_to_database(self, MockRec, MockCalc, MockBound, MockReason):
        svc, db = self._build_service()
        svc = self._configure_service(svc)
        product = make_mock_product()
        rule = make_mock_rule()

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        MockBound.apply_boundaries.return_value = Decimal("110.00")
        MockBound.calculate_change_percent.return_value = Decimal("10.0")
        MockReason.generate.return_value = "Test"

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals())
        db.commit.assert_awaited()

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_updates_rule_last_triggered(self, MockRec, MockCalc, MockBound, MockReason):
        svc, _db = self._build_service()
        svc = self._configure_service(svc)
        product = make_mock_product()
        rule = make_mock_rule()

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        MockBound.apply_boundaries.return_value = Decimal("110.00")
        MockBound.calculate_change_percent.return_value = Decimal("10.0")
        MockReason.generate.return_value = "Test"

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals())
        assert rule.last_triggered_at is not None

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_gets_user_settings(self, MockRec, MockCalc, MockBound, MockReason):
        svc, _db = self._build_service()
        svc = self._configure_service(svc)
        product = make_mock_product()
        rule = make_mock_rule()

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        MockBound.apply_boundaries.return_value = Decimal("110.00")
        MockBound.calculate_change_percent.return_value = Decimal("10.0")
        MockReason.generate.return_value = "Test"

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals())
        svc.settings_service.get_or_create.assert_awaited_once_with(USER_ID)

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_checks_approval_requirement(self, MockRec, MockCalc, MockBound, MockReason):
        svc, _db = self._build_service()
        svc = self._configure_service(svc)
        product = make_mock_product()
        rule = make_mock_rule()

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        MockBound.apply_boundaries.return_value = Decimal("110.00")
        MockBound.calculate_change_percent.return_value = Decimal("10.0")
        MockReason.generate.return_value = "Test"

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals())
        svc.settings_service.check_requires_approval.assert_called_once()


# ============================================================
# 5. Auto-Apply Logic
# ============================================================


class TestAutoApply:
    """Tests for _try_auto_apply and auto-apply triggering."""

    def _build_service(self):
        db = make_mock_db()
        with (
            patch(f"{SERVICE_PATH}.RuleEvaluator"),
            patch(f"{SERVICE_PATH}.SignalProcessor"),
            patch(f"{SERVICE_PATH}.ConfidenceCalculator"),
            patch(f"{SERVICE_PATH}.PriceSyncService"),
            patch(f"{SERVICE_PATH}.SettingsService"),
            patch(f"{SERVICE_PATH}.CompetitorFallbackService"),
        ):
            from services.pricing.recommendation_service import RecommendationService

            svc = RecommendationService(db)
        return svc, db

    @pytest.mark.asyncio
    async def test_auto_apply_calls_approval_service(self):
        svc, db = self._build_service()
        rec = make_mock_recommendation()

        with patch("services.pricing.approval_service.ApprovalService") as MockApproval:
            mock_instance = AsyncMock()
            MockApproval.return_value = mock_instance

            await svc._try_auto_apply(rec, USER_ID)
            MockApproval.assert_called_once_with(db)
            mock_instance.auto_approve_and_apply.assert_awaited_once_with(rec.id, USER_ID)

    @pytest.mark.asyncio
    async def test_auto_apply_handles_exception_gracefully(self):
        svc, _db = self._build_service()
        rec = make_mock_recommendation()

        with patch("services.pricing.approval_service.ApprovalService") as MockApproval:
            MockApproval.return_value.auto_approve_and_apply = AsyncMock(side_effect=Exception("Platform push failed"))

            # Should NOT raise — just logs warning
            await svc._try_auto_apply(rec, USER_ID)

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_auto_apply_triggered_when_no_approval_needed(self, MockRec, MockCalc, MockBound, MockReason):
        """When requires_approval=False and auto_approve_enabled=True → auto-apply."""
        svc, _db = self._build_service()
        product = make_mock_product()
        rule = make_mock_rule()

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        MockBound.apply_boundaries.return_value = Decimal("110.00")
        MockBound.calculate_change_percent.return_value = Decimal("10.0")
        MockReason.generate.return_value = "Test"

        svc.signal_processor.calculate_price_impact = MagicMock(return_value={})
        svc.confidence_calculator.evaluate = AsyncMock(return_value=make_confidence_result(0.8, breakdown={}))
        svc._try_ie_recommendation = AsyncMock(return_value=None)
        svc.settings_service.get_or_create = AsyncMock(return_value=make_mock_settings(auto_approve_enabled=True))
        svc.settings_service.check_requires_approval = MagicMock(return_value=False)

        svc._try_auto_apply = AsyncMock()

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals())
        svc._try_auto_apply.assert_awaited_once()

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_auto_apply_skipped_when_approval_required(self, MockRec, MockCalc, MockBound, MockReason):
        """When requires_approval=True → skip auto-apply."""
        svc, _db = self._build_service()
        product = make_mock_product()
        rule = make_mock_rule()

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        MockBound.apply_boundaries.return_value = Decimal("110.00")
        MockBound.calculate_change_percent.return_value = Decimal("10.0")
        MockReason.generate.return_value = "Test"

        svc.signal_processor.calculate_price_impact = MagicMock(return_value={})
        svc.confidence_calculator.evaluate = AsyncMock(return_value=make_confidence_result(0.8, breakdown={}))
        svc._try_ie_recommendation = AsyncMock(return_value=None)
        svc.settings_service.get_or_create = AsyncMock(return_value=make_mock_settings(auto_approve_enabled=True))
        svc.settings_service.check_requires_approval = MagicMock(return_value=True)

        svc._try_auto_apply = AsyncMock()

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals())
        svc._try_auto_apply.assert_not_awaited()

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_auto_apply_skipped_when_auto_approve_disabled(self, MockRec, MockCalc, MockBound, MockReason):
        """When auto_approve_enabled=False → skip auto-apply even if no approval needed."""
        svc, _db = self._build_service()
        product = make_mock_product()
        rule = make_mock_rule()

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        MockBound.apply_boundaries.return_value = Decimal("110.00")
        MockBound.calculate_change_percent.return_value = Decimal("10.0")
        MockReason.generate.return_value = "Test"

        svc.signal_processor.calculate_price_impact = MagicMock(return_value={})
        svc.confidence_calculator.evaluate = AsyncMock(return_value=make_confidence_result(0.8, breakdown={}))
        svc._try_ie_recommendation = AsyncMock(return_value=None)
        svc.settings_service.get_or_create = AsyncMock(return_value=make_mock_settings(auto_approve_enabled=False))
        svc.settings_service.check_requires_approval = MagicMock(return_value=False)

        svc._try_auto_apply = AsyncMock()

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals())
        svc._try_auto_apply.assert_not_awaited()


# ============================================================
# 6. Query Methods
# ============================================================


@patch(f"{SERVICE_PATH}.PriceRecommendation", _FakePriceRecommendation)
class TestGetPendingRecommendations:
    """Tests for get_pending_recommendations."""

    def _build_service(self):
        db = make_mock_db()
        with (
            patch(f"{SERVICE_PATH}.RuleEvaluator"),
            patch(f"{SERVICE_PATH}.SignalProcessor"),
            patch(f"{SERVICE_PATH}.ConfidenceCalculator"),
            patch(f"{SERVICE_PATH}.PriceSyncService"),
            patch(f"{SERVICE_PATH}.SettingsService"),
            patch(f"{SERVICE_PATH}.CompetitorFallbackService"),
        ):
            from services.pricing.recommendation_service import RecommendationService

            svc = RecommendationService(db)
        return svc, db

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_returns_list(self, mock_select):
        svc, db = self._build_service()
        mock_chain = MagicMock()
        mock_chain.where.return_value = mock_chain
        mock_chain.order_by.return_value = mock_chain
        mock_chain.offset.return_value = mock_chain
        mock_chain.limit.return_value = mock_chain
        mock_select.return_value = mock_chain

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [
            make_mock_recommendation(),
            make_mock_recommendation(),
        ]
        db.execute.return_value = mock_result

        results = await svc.get_pending_recommendations(USER_ID)
        assert isinstance(results, list)
        assert len(results) == 2

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_returns_empty_list(self, mock_select):
        svc, db = self._build_service()
        mock_chain = MagicMock()
        mock_chain.where.return_value = mock_chain
        mock_chain.order_by.return_value = mock_chain
        mock_chain.offset.return_value = mock_chain
        mock_chain.limit.return_value = mock_chain
        mock_select.return_value = mock_chain

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        db.execute.return_value = mock_result

        results = await svc.get_pending_recommendations(USER_ID)
        assert results == []

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_queries_database(self, mock_select):
        svc, db = self._build_service()
        mock_chain = MagicMock()
        mock_chain.where.return_value = mock_chain
        mock_chain.order_by.return_value = mock_chain
        mock_chain.offset.return_value = mock_chain
        mock_chain.limit.return_value = mock_chain
        mock_select.return_value = mock_chain

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        db.execute.return_value = mock_result

        await svc.get_pending_recommendations(USER_ID)
        db.execute.assert_awaited_once()

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_with_product_id_filter(self, mock_select):
        svc, db = self._build_service()
        mock_chain = MagicMock()
        mock_chain.where.return_value = mock_chain
        mock_chain.order_by.return_value = mock_chain
        mock_chain.offset.return_value = mock_chain
        mock_chain.limit.return_value = mock_chain
        mock_select.return_value = mock_chain

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        db.execute.return_value = mock_result

        await svc.get_pending_recommendations(USER_ID, product_id=PRODUCT_ID)
        db.execute.assert_awaited_once()


# 7. expire_old_recommendations: tests/test_price_kept_once_the_stores_have_it.py, on a real session


# ============================================================
# 8. Edge Cases
# ============================================================


class TestEdgeCases:
    """Edge cases across the recommendation service."""

    def _build_service(self):
        db = make_mock_db()
        with (
            patch(f"{SERVICE_PATH}.RuleEvaluator"),
            patch(f"{SERVICE_PATH}.SignalProcessor"),
            patch(f"{SERVICE_PATH}.ConfidenceCalculator"),
            patch(f"{SERVICE_PATH}.PriceSyncService"),
            patch(f"{SERVICE_PATH}.SettingsService"),
            patch(f"{SERVICE_PATH}.CompetitorFallbackService"),
        ):
            from services.pricing.recommendation_service import RecommendationService

            svc = RecommendationService(db)
        # The global cooldown holds nothing back (review C1/C-M1/E2, tests/test_r3b_guards_cooldown.py)
        svc._held_back_by_cooldown = AsyncMock(return_value=None)
        return svc, db

    @pytest.mark.asyncio
    async def test_price_sync_failure_continues_flow(self):
        """If price sync returns False, recommendation still proceeds."""
        svc, _db = self._build_service()
        product = make_mock_product()

        svc.price_sync.sync_product_price = AsyncMock(return_value=False)
        svc._has_pending_recommendation = AsyncMock(return_value=False)
        svc.signal_processor.gather_signals = AsyncMock(return_value={})
        svc.rule_evaluator.find_matching_rule = AsyncMock(return_value=None)
        svc.competitor_fallback.generate = AsyncMock(return_value=None)

        await svc.generate_recommendation(product, USER_ID)
        # Should have reached the fallback (not crashed)
        svc.competitor_fallback.generate.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_price_sync_true_continues_flow(self):
        """If price sync succeeds, recommendation still proceeds."""
        svc, _db = self._build_service()
        product = make_mock_product()

        svc.price_sync.sync_product_price = AsyncMock(return_value=True)
        svc._has_pending_recommendation = AsyncMock(return_value=False)
        svc.signal_processor.gather_signals = AsyncMock(return_value={})
        svc.rule_evaluator.find_matching_rule = AsyncMock(return_value=None)
        svc.competitor_fallback.generate = AsyncMock(return_value=None)

        await svc.generate_recommendation(product, USER_ID)
        svc.signal_processor.gather_signals.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_competitor_fallback_returns_recommendation(self):
        svc, _db = self._build_service()
        product = make_mock_product()
        fallback_rec = make_mock_recommendation()

        svc.price_sync.sync_product_price = AsyncMock(return_value=False)
        svc._has_pending_recommendation = AsyncMock(return_value=False)
        svc.signal_processor.gather_signals = AsyncMock(return_value={})
        svc.rule_evaluator.find_matching_rule = AsyncMock(return_value=None)
        svc.competitor_fallback.generate = AsyncMock(return_value=fallback_rec)

        result = await svc.generate_recommendation(product, USER_ID)
        assert result is fallback_rec


# ============================================================
# 9. Intelligence Environment layer (Phase 5)
# ============================================================


class TestIntelligenceEnvironment:
    """IE result overrides the rule-based price + confidence; merchant boundaries still apply."""

    def _build_service(self):
        db = make_mock_db()
        with (
            patch(f"{SERVICE_PATH}.RuleEvaluator"),
            patch(f"{SERVICE_PATH}.SignalProcessor"),
            patch(f"{SERVICE_PATH}.ConfidenceCalculator"),
            patch(f"{SERVICE_PATH}.PriceSyncService"),
            patch(f"{SERVICE_PATH}.SettingsService"),
            patch(f"{SERVICE_PATH}.CompetitorFallbackService"),
        ):
            from services.pricing.recommendation_service import RecommendationService

            svc = RecommendationService(db)
        return svc, db

    def _configure_service(self, svc, ie_result, confidence=0.8):
        """Rule-based flow mocks, with the IE layer returning `ie_result`."""
        svc.signal_processor.calculate_price_impact = MagicMock(return_value={"impact": 0.1})
        svc.confidence_calculator.evaluate = AsyncMock(return_value=make_confidence_result(confidence))
        svc.settings_service.get_or_create = AsyncMock(return_value=make_mock_settings())
        svc.settings_service.check_requires_approval = MagicMock(return_value=False)
        svc._try_ie_recommendation = AsyncMock(return_value=ie_result)
        svc._try_auto_apply = AsyncMock()
        return svc

    # ── _create_rule_based_recommendation: consuming the IE result ──

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_rule_based_values_kept_when_ie_unavailable(self, MockRec, MockCalc, MockBound, MockReason):
        """IE disabled/failed (None) → the rule price and calculated confidence are used unchanged."""
        svc, _db = self._build_service()
        svc = self._configure_service(svc, ie_result=None, confidence=0.8)
        product = make_mock_product()
        rule = make_mock_rule()
        signals = MarketSignals(sentiment_score=Decimal("0.5"))

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        MockBound.apply_boundaries.return_value = Decimal("108.00")
        MockBound.calculate_change_percent.return_value = Decimal("8.0")
        MockReason.generate.return_value = "Test"

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, signals)

        svc._try_ie_recommendation.assert_awaited_once_with(product, signals, rule)
        MockBound.apply_boundaries.assert_called_once_with(Decimal("110.00"), product, rule, MARGIN)
        kwargs = MockRec.call_args.kwargs
        assert kwargs["recommended_price"] == Decimal("108.00")
        assert kwargs["change_percent"] == Decimal("8.0")
        assert kwargs["confidence_score"] == 0.8
        assert not [key for key in kwargs["factors"] if key.startswith("ie_")]

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_ie_result_overrides_price_and_confidence(self, MockRec, MockCalc, MockBound, MockReason):
        svc, _db = self._build_service()
        ie_result = make_ie_result(suggested_price=120.0, calibrated_confidence=0.91)
        svc = self._configure_service(svc, ie_result=ie_result, confidence=0.8)
        settings = svc.settings_service.get_or_create.return_value
        product = make_mock_product(current_price=Decimal("100.00"))
        rule = make_mock_rule()

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        # Boundary enforcement answers per input price: rule price 110 → 110.00, IE price 120 → 118.00
        bounded = {Decimal("110.00"): Decimal("110.00"), Decimal("120.0"): Decimal("118.00")}
        MockBound.apply_boundaries.side_effect = lambda price, _product, _rule, _margin: bounded[price]
        MockBound.calculate_change_percent.side_effect = lambda current, new: (new - current) / current * 100
        MockReason.generate.return_value = "Test"

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals())

        # The IE price goes through the same boundary enforcement as the rule price
        assert MockBound.apply_boundaries.call_args_list == [
            call(Decimal("110.00"), product, rule, MARGIN),
            call(Decimal("120.0"), product, rule, MARGIN),
        ]
        kwargs = MockRec.call_args.kwargs
        assert kwargs["recommended_price"] == Decimal("118.00")
        assert kwargs["change_percent"] == Decimal("18.00")
        assert kwargs["confidence_score"] == 0.91
        # Approval is decided on the values that are actually recommended
        svc.settings_service.check_requires_approval.assert_called_once_with(product, Decimal("18.00"), 0.91, settings)

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.BoundaryEnforcer")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_ie_metadata_stored_in_factors(self, MockRec, MockCalc, MockBound, MockReason):
        """The context snapshot records which IE run produced the recommendation."""
        svc, _db = self._build_service()
        svc = self._configure_service(svc, ie_result=make_ie_result(calibrated_confidence=0.91))
        product = make_mock_product()
        rule = make_mock_rule()

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        MockBound.apply_boundaries.return_value = Decimal("120.00")
        MockBound.calculate_change_percent.return_value = Decimal("20.0")
        MockReason.generate.return_value = "Test"

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals())

        factors = MockRec.call_args.kwargs["factors"]
        assert factors["ie_status"] == "success"
        assert factors["ie_pipeline_version"] == "ie-test"
        assert factors["ie_calibrated_confidence"] == 0.91
        assert factors["ie_raw_confidence"] == 0.75
        assert factors["ie_total_duration_ms"] == 3.2
        assert factors["ie_experiment"] == {"strategy_name": "aggressive", "arm_index": 2, "is_exploration": True}
        assert factors["ie_calibration"] == {"method": "isotonic", "sample_count": 40, "is_reliable": True}
        assert factors["ie_warnings"] == ["Context injection failed; scoring without historical context"]
        assert factors["ie_timings"] == {"scoring_engine": {"duration_ms": 1.5, "success": True, "error": None}}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("ie_price", "expected_price", "expected_change"),
        [
            (150.0, Decimal("115.00"), Decimal("15.00")),  # above the merchant's max_price
            (60.0, Decimal("90.00"), Decimal("-10.00")),  # below the merchant's min_price
        ],
    )
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_ie_price_is_clamped_to_merchant_price_bounds(
        self, MockRec, MockCalc, MockReason, ie_price, expected_price, expected_change
    ):
        """Guardrail (real BoundaryEnforcer): an IE price outside min_price/max_price is never recommended."""
        svc, _db = self._build_service()
        svc = self._configure_service(svc, ie_result=make_ie_result(suggested_price=ie_price))
        product = make_mock_product(
            current_price=Decimal("100.00"), min_price=Decimal("90.00"), max_price=Decimal("115.00")
        )
        rule = make_mock_rule()
        rule.min_price = None
        rule.max_price = None
        rule.max_change_percent = Decimal("50")

        MockCalc.calculate_new_price.return_value = Decimal("110.00")
        MockReason.generate.return_value = "Test"

        await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals())

        kwargs = MockRec.call_args.kwargs
        assert kwargs["recommended_price"] == expected_price
        assert kwargs["change_percent"] == expected_change

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("current", "ie_price"),
        [(Decimal("0.40"), 0.004), (Decimal("100.00"), 100.0)],
        ids=["zero in whole cents", "the price it has"],
    )
    @patch(f"{SERVICE_PATH}.ReasoningGenerator")
    @patch(f"{SERVICE_PATH}.PriceCalculator")
    @patch(f"{SERVICE_PATH}.PriceRecommendation")
    async def test_an_ie_price_that_is_no_new_price_is_not_recommended(
        self, MockRec, MockCalc, MockReason, current, ie_price
    ):
        """As for the rule's own price (2026-12-24)."""
        svc, _db = self._build_service()
        svc = self._configure_service(svc, ie_result=make_ie_result(suggested_price=ie_price))
        product = make_mock_product(current_price=current)
        rule = make_mock_rule()
        rule.min_price = None
        rule.max_price = None
        rule.max_change_percent = Decimal("100")

        MockCalc.calculate_new_price.return_value = current * Decimal("1.10")
        MockReason.generate.return_value = "Test"

        assert await svc._create_rule_based_recommendation(product, USER_ID, rule, {}, MarketSignals()) is None
        MockRec.assert_not_called()

    # ── _try_ie_recommendation: orchestrator call + graceful degradation ──
    # Since 2026-12-16 (BUG-319) only for a merchant in ie_flags.IE_ENABLED_MERCHANTS (nobody by
    # default; tests/test_r3b_guards_ie_gate.py): these tests allowlist the product's merchant.

    @staticmethod
    def _allowlisted_product():
        product = make_mock_product()
        product.user_id = USER_ID
        return product

    @staticmethod
    def _ie_enabled():
        return patch(f"{SERVICE_PATH}.ie_flags.IE_ENABLED_MERCHANTS", frozenset({str(USER_ID)}))

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["success", "partial"])
    async def test_try_ie_returns_usable_result(self, status):
        from services.pricing.rule_evaluator import MarketSignals

        svc, _db = self._build_service()
        ie_result = make_ie_result(status=status)

        with self._ie_enabled(), patch(f"{SERVICE_PATH}.create_ie_orchestrator") as mock_factory:
            orchestrator = mock_factory.return_value
            orchestrator.generate_recommendation.return_value = ie_result

            result = await svc._try_ie_recommendation(self._allowlisted_product(), MarketSignals(), make_mock_rule())

        assert result is ie_result
        orchestrator.generate_recommendation.assert_called_once()
        product_context = orchestrator.generate_recommendation.call_args.args[0]
        assert product_context["product_id"] == str(PRODUCT_ID)
        assert product_context["current_price"] == 100.0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["fallback", "error"])
    async def test_try_ie_ignores_unusable_result(self, status):
        """FALLBACK / ERROR results are not applied — the caller keeps the rule-based flow."""
        from services.pricing.rule_evaluator import MarketSignals

        svc, _db = self._build_service()

        with self._ie_enabled(), patch(f"{SERVICE_PATH}.create_ie_orchestrator") as mock_factory:
            mock_factory.return_value.generate_recommendation.return_value = make_ie_result(status=status)

            result = await svc._try_ie_recommendation(self._allowlisted_product(), MarketSignals(), make_mock_rule())

        assert result is None

    @pytest.mark.asyncio
    async def test_try_ie_returns_none_when_orchestrator_fails(self):
        """An IE failure must never block the recommendation."""
        from services.pricing.rule_evaluator import MarketSignals

        svc, _db = self._build_service()

        with self._ie_enabled(), patch(f"{SERVICE_PATH}.create_ie_orchestrator") as mock_factory:
            mock_factory.return_value.generate_recommendation.side_effect = RuntimeError("scoring engine down")

            result = await svc._try_ie_recommendation(self._allowlisted_product(), MarketSignals(), make_mock_rule())

        assert result is None
        mock_factory.return_value.generate_recommendation.assert_called_once()
