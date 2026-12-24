# backend/tests/test_confidence_calculator.py
"""
Comprehensive tests for ConfidenceCalculator — calculates confidence scores
for price recommendations based on 5 weighted factors.

Tests cover:
- Initialization (with/without db)
- calculate() overall pipeline + weighted formula
- _score_data_quality (mentions, sentiment, competitor tiers)
- _score_signal_agreement (all agree, mixed, empty)
- _score_rule_confidence (all 5 rule types + no rule)
- _score_historical_accuracy (with/without db, delegation)
- _stability_score / measure_volatility (volatility thresholds, linear interpolation, missing data)
- _calculate_price_volatility (coefficient of variation, edge cases)
- _calculate_sentiment_volatility (normalization, edge cases)
- _score_impact_agreement (the session-backed signal agreement, on SignalProcessor's flat numbers)
- CONFIDENCE_HISTORY_MODE: the confidence in force, shadow and live
- get_confidence_breakdown (structure + values)
- Edge cases (zero data, max data, clamping)

BUG-325 (2026-12-16) changed what some tests here pinned:
- too few samples (fewer than 3 price changes, fewer than 5 posts) and a zero mean measure
  nothing (None), where they returned 0.05, "assume stable";
- market stability comes from a Volatility reading (_stability_score): no sample on either side
  is neutral (0.5), one side alone counts at full weight; _score_market_stability is gone;
- the price history is read for the owner (user_id) as well as the product;
- the volatility reads fetch the one column they use (new_price, compound_score), not whole
  rows, so their stand-in results are plain numbers;
- calculate() is the confidence in force: in shadow mode (the default) historical accuracy and
  market stability are the neutral 0.5 of before, whatever the database holds, so the weighted
  formula is tested on ConfidenceScores;
- in shadow mode the breakdown is the one of before (no volatility figures); the measured ones
  are in the shadow record, or in the breakdown in live mode.
The database-backed behaviour is tested on SQLite rows in tests/test_r3b_confidence_history.py.

Total: ~110 tests
"""

import sys
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

# === Import isolation ===
for mod in [
    "db.session",
    "models.product",
    "models.pricing_rule",
    "models.price_history",
    "models.sentiment",
    "models.competitor",
]:
    if mod not in sys.modules:
        sys.modules[mod] = MagicMock()

# Fix: MagicMock.__ge__ returns NotImplemented by default,
# causing TypeError when compared with datetime.
# Configure model column mocks to support SQLAlchemy-style comparisons.
_ph = sys.modules["models.price_history"]
try:
    _ph.PriceHistory.created_at.__ge__ = MagicMock(return_value=MagicMock())
    _ph.PriceHistory.created_at.__le__ = MagicMock(return_value=MagicMock())
    _ph.PriceHistory.product_id.__eq__ = MagicMock(return_value=MagicMock())
except (AttributeError, TypeError):
    pass  # Real SQLAlchemy model — operators already work

_sent = sys.modules["models.sentiment"]
try:
    _sent.Sentiment.analyzed_at.__ge__ = MagicMock(return_value=MagicMock())
    _sent.Sentiment.analyzed_at.__le__ = MagicMock(return_value=MagicMock())
    _sent.Sentiment.product_id.__eq__ = MagicMock(return_value=MagicMock())
except (AttributeError, TypeError):
    pass  # Real SQLAlchemy model — operators already work


from services.pricing import confidence_calculator as confidence_module
from services.pricing.confidence_calculator import ConfidenceCalculator, ConfidenceScores, Volatility
from services.pricing.rule_evaluator import MarketSignals

SERVICE_PATH = "services.pricing.confidence_calculator"

# ============================================================
# Helpers
# ============================================================

USER_ID = uuid4()
PRODUCT_ID = uuid4()
COMP_A = uuid4()
COMP_B = uuid4()
COMP_C = uuid4()


def make_signals(**kwargs):
    return MarketSignals(**kwargs)


def make_async_db(rows):
    """AsyncSession stand-in: `(await db.execute(stmt)).scalars().all()` returns `rows` (the
    volatility reads fetch one column: the prices, or the posts' scores, as plain numbers)."""
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)
    return db


def make_impacts_all_positive():
    return {
        "sentiment": {"contribution_percent": 3.0},
        "competitor": {"contribution_percent": 2.0},
        "total_contribution_percent": 5.0,
    }


def make_impacts_all_negative():
    return {
        "sentiment": {"contribution_percent": -3.0},
        "competitor": {"contribution_percent": -2.0},
        "total_contribution_percent": -5.0,
    }


def make_impacts_mixed():
    return {
        "sentiment": {"contribution_percent": 3.0},
        "competitor": {"contribution_percent": -2.0},
        "total_contribution_percent": 1.0,
    }


# ============================================================
# 1. Initialization
# ============================================================


class TestConfidenceCalculatorInit:
    def test_init_without_db(self):
        calc = ConfidenceCalculator()
        assert calc.db is None

    def test_init_with_db(self):
        db = MagicMock()
        calc = ConfidenceCalculator(db=db)
        assert calc.db is db

    def test_class_constants(self):
        assert ConfidenceCalculator.MIN_MENTIONS_FOR_HIGH_CONFIDENCE == 100
        assert ConfidenceCalculator.MIN_MENTIONS_FOR_MEDIUM_CONFIDENCE == 25
        assert ConfidenceCalculator.LOW_VOLATILITY_THRESHOLD == Decimal("0.05")
        assert ConfidenceCalculator.HIGH_VOLATILITY_THRESHOLD == Decimal("0.15")


# ============================================================
# 2. _score_data_quality
# ============================================================


class TestScoreDataQuality:
    def setup_method(self):
        self.calc = ConfidenceCalculator()

    def test_zero_data(self):
        signals = make_signals()
        score = self.calc._score_data_quality(signals)
        assert score == Decimal("0.0")

    def test_high_mentions(self):
        signals = make_signals(mention_count_24h=100)
        score = self.calc._score_data_quality(signals)
        assert score >= Decimal("0.4")

    def test_medium_mentions(self):
        signals = make_signals(mention_count_24h=50)
        score = self.calc._score_data_quality(signals)
        assert Decimal("0.25") <= score <= Decimal("1.0")

    def test_low_mentions(self):
        signals = make_signals(mention_count_24h=5)
        score = self.calc._score_data_quality(signals)
        assert score >= Decimal("0.1")

    def test_sentiment_score_present(self):
        signals = make_signals(sentiment_score=Decimal("0.5"))
        score = self.calc._score_data_quality(signals)
        assert score >= Decimal("0.2")

    def test_sentiment_with_change(self):
        signals = make_signals(
            sentiment_score=Decimal("0.5"),
            sentiment_change_24h=Decimal("0.1"),
        )
        score = self.calc._score_data_quality(signals)
        assert score >= Decimal("0.3")  # 0.2 + 0.1

    def test_one_competitor(self):
        signals = make_signals(competitor_prices={COMP_A: Decimal("99")})
        score = self.calc._score_data_quality(signals)
        assert score >= Decimal("0.2")

    def test_three_plus_competitors(self):
        signals = make_signals(
            competitor_prices={
                COMP_A: Decimal("99"),
                COMP_B: Decimal("95"),
                COMP_C: Decimal("105"),
            }
        )
        score = self.calc._score_data_quality(signals)
        assert score >= Decimal("0.3")

    def test_all_data_present(self):
        signals = make_signals(
            mention_count_24h=200,
            sentiment_score=Decimal("0.8"),
            sentiment_change_24h=Decimal("0.2"),
            competitor_prices={
                COMP_A: Decimal("99"),
                COMP_B: Decimal("95"),
                COMP_C: Decimal("105"),
            },
        )
        score = self.calc._score_data_quality(signals)
        # 0.4 + 0.2 + 0.1 + 0.3 = 1.0
        assert score == Decimal("1.0")

    def test_capped_at_one(self):
        """Even with max data, score shouldn't exceed 1.0."""
        signals = make_signals(
            mention_count_24h=1000,
            sentiment_score=Decimal("0.9"),
            sentiment_change_24h=Decimal("0.5"),
            competitor_prices={
                COMP_A: Decimal("99"),
                COMP_B: Decimal("95"),
                COMP_C: Decimal("105"),
            },
        )
        score = self.calc._score_data_quality(signals)
        assert score <= Decimal("1.0")

    def test_mention_boundary_25(self):
        score_24 = self.calc._score_data_quality(make_signals(mention_count_24h=24))
        score_25 = self.calc._score_data_quality(make_signals(mention_count_24h=25))
        assert score_25 > score_24

    def test_mention_boundary_100(self):
        score_99 = self.calc._score_data_quality(make_signals(mention_count_24h=99))
        score_100 = self.calc._score_data_quality(make_signals(mention_count_24h=100))
        assert score_100 > score_99


# ============================================================
# 3. _score_signal_agreement
# ============================================================


class TestScoreSignalAgreement:
    def setup_method(self):
        self.calc = ConfidenceCalculator()

    def test_all_positive(self):
        score = self.calc._score_signal_agreement(make_impacts_all_positive())
        assert score == Decimal("1.0")

    def test_all_negative(self):
        score = self.calc._score_signal_agreement(make_impacts_all_negative())
        assert score == Decimal("1.0")

    def test_mixed_signals(self):
        score = self.calc._score_signal_agreement(make_impacts_mixed())
        assert score < Decimal("1.0")

    def test_empty_impacts(self):
        score = self.calc._score_signal_agreement({})
        assert score == Decimal("0.5")

    def test_only_total_key(self):
        """total_contribution_percent is skipped."""
        score = self.calc._score_signal_agreement({"total_contribution_percent": 5.0})
        assert score == Decimal("0.5")

    def test_three_positive_one_negative(self):
        impacts = {
            "a": {"contribution_percent": 3.0},
            "b": {"contribution_percent": 2.0},
            "c": {"contribution_percent": 1.0},
            "d": {"contribution_percent": -1.0},
        }
        score = self.calc._score_signal_agreement(impacts)
        # 3/4 = 0.75 → score 0.8
        assert score == Decimal("0.8")

    def test_two_positive_two_negative(self):
        impacts = {
            "a": {"contribution_percent": 3.0},
            "b": {"contribution_percent": 2.0},
            "c": {"contribution_percent": -3.0},
            "d": {"contribution_percent": -2.0},
        }
        score = self.calc._score_signal_agreement(impacts)
        # 2/4 = 0.50 → score 0.6
        assert score == Decimal("0.6")

    def test_one_positive_three_negative(self):
        impacts = {
            "a": {"contribution_percent": 1.0},
            "b": {"contribution_percent": -3.0},
            "c": {"contribution_percent": -2.0},
            "d": {"contribution_percent": -1.0},
        }
        score = self.calc._score_signal_agreement(impacts)
        # 3/4 = 0.75 → score 0.8
        assert score == Decimal("0.8")

    def test_non_dict_impact_skipped(self):
        """Entries that aren't dicts with contribution_percent are skipped."""
        impacts = {
            "a": {"contribution_percent": 3.0},
            "b": "not a dict",
            "c": {"no_contribution": True},
        }
        score = self.calc._score_signal_agreement(impacts)
        # Only 1 contribution → all positive → 1.0
        assert score == Decimal("1.0")

    def test_zero_contributions_treated_as_neutral(self):
        impacts = {
            "a": {"contribution_percent": 0},
            "b": {"contribution_percent": 0},
        }
        score = self.calc._score_signal_agreement(impacts)
        # 0 positive, 0 negative → majority=0, total=2, ratio=0 → 0.3
        assert score == Decimal("0.3")

    def test_numbers_are_not_read(self):
        """
        Review E-M1: SignalProcessor.calculate_price_impact returns one number per signal, which
        this reading skips, so it is 0.5 for every recommendation. Kept: it is the snapshot's
        (shadow mode) reading; the session-backed one is _score_impact_agreement.
        """
        impacts = {"sentiment": 1.5, "volume": 2.0, "viral": 5.0, "trend": 0.3}
        assert self.calc._score_signal_agreement(impacts) == Decimal("0.5")


class TestScoreImpactAgreement:
    """The session-backed signal agreement, on SignalProcessor's impacts (review E-M1)."""

    def setup_method(self):
        self.calc = ConfidenceCalculator()

    @pytest.mark.parametrize(
        ("impacts", "expected"),
        [
            ({"sentiment": 1.5, "volume": 2.0, "viral": 5.0, "trend": 0.3}, "1.0"),
            ({"sentiment": -1.5, "volume": -2.0}, "1.0"),
            ({"sentiment": 1.5, "volume": 2.0, "viral": 5.0, "trend": -0.3}, "0.8"),
            ({"sentiment": 1.5, "volume": 2.0, "trend": -0.3}, "0.6"),
            ({"sentiment": 1.5, "volume": -2.0}, "0.3"),
            ({"sentiment": 1.5, "volume": 2.0, "viral": -5.0, "trend": -0.3}, "0.3"),
            ({"sentiment": 1.5}, "0.5"),
            ({}, "0.5"),
        ],
    )
    def test_directions_of_the_signals(self, impacts, expected):
        assert self.calc._score_impact_agreement(impacts) == Decimal(expected)

    def test_zeros_point_nowhere(self):
        assert self.calc._score_impact_agreement({"sentiment": 0.0, "volume": 2.0}) == Decimal("0.5")

    def test_non_numbers_are_skipped(self):
        impacts = {"a": True, "b": "up", "c": float("nan"), "d": float("inf"), "e": None, "f": 1.0, "g": 2}
        assert self.calc._score_impact_agreement(impacts) == Decimal("1.0")

    def test_decimals_count(self):
        assert self.calc._score_impact_agreement({"a": Decimal("1"), "b": Decimal("-1")}) == Decimal("0.3")

    def test_contribution_entries_count_and_a_tie_is_low(self):
        """A 1:1 tie is 0.3 here; the snapshot's reading scores it 0.6, above neutral."""
        impacts = make_impacts_mixed()
        assert self.calc._score_impact_agreement(impacts) == Decimal("0.3")
        assert self.calc._score_signal_agreement(impacts) == Decimal("0.6")

    def test_total_is_skipped(self):
        assert self.calc._score_impact_agreement({"total_contribution_percent": 5.0, "a": 1.0}) == Decimal("0.5")

    def test_not_a_mapping_is_neutral(self):
        assert self.calc._score_impact_agreement(None) == Decimal("0.5")


class TestConfidenceHistoryMode:
    def test_shadow_by_default(self):
        """Switching to "live" is the owner's decision (BUG-325)."""
        assert confidence_module.CONFIDENCE_HISTORY_MODE == "shadow"

    @pytest.mark.parametrize(
        ("value", "expected"),
        [("live", "live"), ("shadow", "shadow"), ("Live", "shadow"), ("", "shadow"), (None, "shadow")],
    )
    def test_only_live_is_live(self, monkeypatch, value, expected):
        monkeypatch.setattr(confidence_module, "CONFIDENCE_HISTORY_MODE", value)
        assert confidence_module.confidence_mode() == expected


# ============================================================
# 4. _score_rule_confidence
# ============================================================


class TestScoreRuleConfidence:
    def setup_method(self):
        self.calc = ConfidenceCalculator()

    def test_no_rule_type(self):
        signals = make_signals()
        assert self.calc._score_rule_confidence(None, signals) == Decimal("0.5")

    def test_sentiment_high_mentions(self):
        signals = make_signals(mention_count_24h=200)
        score = self.calc._score_rule_confidence("sentiment_threshold", signals)
        assert score == Decimal("0.9")

    def test_sentiment_medium_mentions(self):
        signals = make_signals(mention_count_24h=50)
        score = self.calc._score_rule_confidence("sentiment_threshold", signals)
        assert score == Decimal("0.7")

    def test_sentiment_low_mentions(self):
        signals = make_signals(mention_count_24h=5)
        score = self.calc._score_rule_confidence("sentiment_threshold", signals)
        assert score == Decimal("0.5")

    def test_competitor_with_prices(self):
        signals = make_signals(competitor_prices={COMP_A: Decimal("99")})
        score = self.calc._score_rule_confidence("competitor_relative", signals)
        assert score == Decimal("0.95")

    def test_competitor_without_prices(self):
        signals = make_signals()
        score = self.calc._score_rule_confidence("competitor_relative", signals)
        assert score == Decimal("0.3")

    def test_time_based_always_high(self):
        signals = make_signals()
        score = self.calc._score_rule_confidence("time_based", signals)
        assert score == Decimal("1.0")

    def test_volume_surge_high_ratio(self):
        signals = make_signals(mention_count_24h=400, mention_baseline=100)
        score = self.calc._score_rule_confidence("volume_surge", signals)
        assert score == Decimal("0.9")

    def test_volume_surge_medium_ratio(self):
        signals = make_signals(mention_count_24h=250, mention_baseline=100)
        score = self.calc._score_rule_confidence("volume_surge", signals)
        assert score == Decimal("0.75")

    def test_volume_surge_low_ratio(self):
        signals = make_signals(mention_count_24h=150, mention_baseline=100)
        score = self.calc._score_rule_confidence("volume_surge", signals)
        assert score == Decimal("0.6")

    def test_volume_surge_zero_baseline(self):
        signals = make_signals(mention_count_24h=100, mention_baseline=0)
        score = self.calc._score_rule_confidence("volume_surge", signals)
        assert score == Decimal("0.5")

    def test_viral_high_reach(self):
        signals = make_signals(viral_reach=200000)
        score = self.calc._score_rule_confidence("viral_detection", signals)
        assert score == Decimal("0.9")

    def test_viral_medium_reach(self):
        signals = make_signals(viral_reach=75000)
        score = self.calc._score_rule_confidence("viral_detection", signals)
        assert score == Decimal("0.75")

    def test_viral_low_reach(self):
        signals = make_signals(viral_reach=10000)
        score = self.calc._score_rule_confidence("viral_detection", signals)
        assert score == Decimal("0.6")

    def test_unknown_rule_type(self):
        signals = make_signals()
        score = self.calc._score_rule_confidence("unknown_type", signals)
        assert score == Decimal("0.5")


# ============================================================
# 5. _score_historical_accuracy
# ============================================================


class TestScoreHistoricalAccuracy:
    @pytest.mark.asyncio
    async def test_no_db_returns_default(self):
        calc = ConfidenceCalculator(db=None)
        score = await calc._score_historical_accuracy("sentiment_threshold", USER_ID)
        assert score == Decimal("0.5")

    @pytest.mark.asyncio
    async def test_no_rule_type_returns_default(self):
        calc = ConfidenceCalculator(db=MagicMock())
        score = await calc._score_historical_accuracy(None, USER_ID)
        assert score == Decimal("0.5")

    @pytest.mark.asyncio
    async def test_no_user_id_returns_default(self):
        calc = ConfidenceCalculator(db=MagicMock())
        score = await calc._score_historical_accuracy("sentiment_threshold", None)
        assert score == Decimal("0.5")

    @pytest.mark.asyncio
    @patch("services.pricing.outcome_service.OutcomeService")
    async def test_delegates_to_outcome_service(self, MockOS):
        mock_instance = MagicMock()
        mock_instance.get_historical_accuracy_for_rule_type = AsyncMock(return_value=Decimal("0.85"))
        MockOS.return_value = mock_instance

        db = MagicMock()
        calc = ConfidenceCalculator(db=db)
        score = await calc._score_historical_accuracy("sentiment_threshold", USER_ID)
        assert score == Decimal("0.85")
        MockOS.assert_called_once_with(db)
        mock_instance.get_historical_accuracy_for_rule_type.assert_awaited_once_with(USER_ID, "sentiment_threshold")


# ============================================================
# 6. _score_market_stability
# ============================================================


class TestMarketStability:
    """_stability_score(): market stability from a Volatility reading (BUG-325)."""

    def setup_method(self):
        self.calc = ConfidenceCalculator()

    def test_no_sample_is_neutral(self):
        """No price and no sentiment sample: 0.5, as without a session (was 1.0, "stable")."""
        assert self.calc._stability_score(Volatility()) == Decimal("0.5")

    def test_low_volatility_high_stability(self):
        # combined = 0.02*0.6 + 0.01*0.4 = 0.016 < 0.05 → 1.0
        score = self.calc._stability_score(Volatility(price=Decimal("0.02"), sentiment=Decimal("0.01")))
        assert score == Decimal("1.0")

    def test_high_volatility_low_stability(self):
        # combined = 0.20*0.6 + 0.15*0.4 = 0.12+0.06 = 0.18 > 0.15 → 0.3
        score = self.calc._stability_score(Volatility(price=Decimal("0.20"), sentiment=Decimal("0.15")))
        assert score == Decimal("0.3")

    def test_mid_volatility_interpolated(self):
        # combined = 0.10*0.6 + 0.05*0.4 = 0.06+0.02 = 0.08
        # in range [0.05, 0.15], position = (0.08-0.05)/0.10 = 0.3
        # score = 1.0 - 0.3*0.7 = 1.0 - 0.21 = 0.79
        score = self.calc._stability_score(Volatility(price=Decimal("0.10"), sentiment=Decimal("0.05")))
        assert score == Decimal("0.79")

    def test_exactly_at_low_threshold(self):
        # combined = 0.05*0.6 + 0.05*0.4 = 0.05 → exactly at low → 1.0
        score = self.calc._stability_score(Volatility(price=Decimal("0.05"), sentiment=Decimal("0.05")))
        assert score == Decimal("1.0")

    def test_exactly_at_high_threshold(self):
        # combined = 0.15*0.6 + 0.15*0.4 = 0.15 → exactly at high → 0.3
        score = self.calc._stability_score(Volatility(price=Decimal("0.15"), sentiment=Decimal("0.15")))
        assert score == Decimal("0.3")

    def test_price_alone_counts_at_full_weight(self):
        """0.08 alone → 0.79. With an assumed 0.05 for the missing sentiment it read 0.87."""
        assert self.calc._stability_score(Volatility(price=Decimal("0.08"))) == Decimal("0.79")

    def test_sentiment_alone_counts_at_full_weight(self):
        assert self.calc._stability_score(Volatility(sentiment=Decimal("0.20"))) == Decimal("0.3")
        assert self.calc._stability_score(Volatility(sentiment=Decimal("0.02"))) == Decimal("1.0")


class TestVolatility:
    """The volatility reading and its manual-review marker (both modes)."""

    def test_combined_weights_both_sides(self):
        assert Volatility(price=Decimal("0.16"), sentiment=Decimal("0.02")).combined == Decimal("0.104")

    def test_combined_of_one_side_is_that_side(self):
        assert Volatility(price=Decimal("0.16")).combined == Decimal("0.16")
        assert Volatility(sentiment=Decimal("0.36")).combined == Decimal("0.36")
        assert Volatility().combined is None

    def test_combined_at_the_threshold_is_market_volatility(self):
        reading = Volatility(price=Decimal("0.15"), sentiment=Decimal("0.15"))
        assert reading.is_high is True
        assert reading.manual_review() == {"source": "market_volatility", "combined": 0.15, "threshold": 0.15}

    def test_a_volatile_price_diluted_by_calm_sentiment_is_price_volatility(self):
        reading = Volatility(price=Decimal("0.16"), sentiment=Decimal("0.02"))
        assert (reading.combined_is_high, reading.price_is_high, reading.is_high) == (False, True, True)
        assert reading.manual_review() == {"source": "price_volatility", "price": 0.16, "threshold": 0.15}

    def test_below_the_threshold_is_no_marker(self):
        reading = Volatility(price=Decimal("0.14"), sentiment=Decimal("0.14"))
        assert reading.is_high is False
        assert reading.manual_review() is None
        assert Volatility().manual_review() is None


class TestMeasureVolatility:
    """measure_volatility(): what is read, and for whom."""

    @pytest.mark.asyncio
    async def test_no_db_reads_nothing(self):
        result = await ConfidenceCalculator(db=None).measure_volatility(PRODUCT_ID, user_id=USER_ID)
        assert result == Volatility()

    @pytest.mark.asyncio
    async def test_no_product_id_reads_nothing(self):
        db = make_async_db([])
        result = await ConfidenceCalculator(db=db).measure_volatility(None, user_id=USER_ID)
        assert result == Volatility()
        db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reads_the_owners_price_history_and_the_sentiment(self):
        calc = ConfidenceCalculator(db=MagicMock())
        calc._calculate_price_volatility = AsyncMock(return_value=Decimal("0.08"))
        calc._calculate_sentiment_volatility = AsyncMock(return_value=Decimal("0.04"))

        result = await calc.measure_volatility(PRODUCT_ID, user_id=USER_ID)

        assert result == Volatility(price=Decimal("0.08"), sentiment=Decimal("0.04"))
        calc._calculate_price_volatility.assert_awaited_once_with(PRODUCT_ID, user_id=USER_ID)
        calc._calculate_sentiment_volatility.assert_awaited_once_with(PRODUCT_ID)

    @pytest.mark.asyncio
    async def test_no_price_history_is_read_without_the_owner(self):
        """PriceHistory is read for the owner and the product (tenant isolation), never for the product alone."""
        calc = ConfidenceCalculator(db=MagicMock())
        calc._calculate_price_volatility = AsyncMock(return_value=Decimal("0.30"))
        calc._calculate_sentiment_volatility = AsyncMock(return_value=Decimal("0.01"))

        result = await calc.measure_volatility(PRODUCT_ID, user_id=None)

        assert result == Volatility(sentiment=Decimal("0.01"))
        calc._calculate_price_volatility.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_price_alone_when_sentiment_is_not_wanted(self):
        calc = ConfidenceCalculator(db=MagicMock())
        calc._calculate_price_volatility = AsyncMock(return_value=Decimal("0.16"))
        calc._calculate_sentiment_volatility = AsyncMock(return_value=Decimal("0.01"))

        result = await calc.measure_volatility(PRODUCT_ID, user_id=USER_ID, include_sentiment=False)

        assert result == Volatility(price=Decimal("0.16"))
        calc._calculate_sentiment_volatility.assert_not_awaited()


# ============================================================
# 7. _calculate_price_volatility
# ============================================================


class TestCalculatePriceVolatility:
    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_insufficient_data_measures_nothing(self, mock_select):
        """Fewer than 3 changes: None, no measure (BUG-325; was 0.05, "assume stable")."""
        mock_select.return_value.where.return_value.order_by.return_value = MagicMock()
        db = make_async_db([Decimal("100.00"), Decimal("101.00")])  # Only 2 < 3
        calc = ConfidenceCalculator(db=db)
        result = await calc._calculate_price_volatility(PRODUCT_ID, user_id=USER_ID)
        assert result is None

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_zero_mean_measures_nothing(self, mock_select):
        """A mean price of zero has no coefficient of variation: None (was 0.05)."""
        mock_select.return_value.where.return_value.order_by.return_value = MagicMock()
        history = [Decimal("0") for _ in range(5)]  # the prices fetched (new_price)
        db = make_async_db(history)
        calc = ConfidenceCalculator(db=db)
        result = await calc._calculate_price_volatility(PRODUCT_ID, user_id=USER_ID)
        assert result is None

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_stable_prices_low_volatility(self, mock_select):
        mock_select.return_value.where.return_value.order_by.return_value = MagicMock()
        history = [Decimal("100.00") for _ in range(10)]
        db = make_async_db(history)
        calc = ConfidenceCalculator(db=db)
        result = await calc._calculate_price_volatility(PRODUCT_ID, user_id=USER_ID)
        assert result == Decimal("0.00")

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_volatile_prices_high_volatility(self, mock_select):
        mock_select.return_value.where.return_value.order_by.return_value = MagicMock()
        history = [Decimal("50"), Decimal("150"), Decimal("50"), Decimal("150"), Decimal("50")]
        db = make_async_db(history)
        calc = ConfidenceCalculator(db=db)
        result = await calc._calculate_price_volatility(PRODUCT_ID, user_id=USER_ID)
        assert result > Decimal("0.10")

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_capped_at_050(self, mock_select):
        mock_select.return_value.where.return_value.order_by.return_value = MagicMock()
        history = [Decimal("1"), Decimal("1000"), Decimal("1"), Decimal("1000"), Decimal("1")]
        db = make_async_db(history)
        calc = ConfidenceCalculator(db=db)
        result = await calc._calculate_price_volatility(PRODUCT_ID, user_id=USER_ID)
        assert result <= Decimal("0.50")


# ============================================================
# 8. _calculate_sentiment_volatility
# ============================================================


class TestCalculateSentimentVolatility:
    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_insufficient_data_measures_nothing(self, mock_select):
        """Fewer than 5 posts: None, no measure (BUG-325; was 0.05, "assume stable")."""
        mock_select.return_value.where.return_value.order_by.return_value.limit.return_value = MagicMock()
        db = make_async_db([Decimal("0.5") for _ in range(3)])  # Only 3 < 5
        calc = ConfidenceCalculator(db=db)
        result = await calc._calculate_sentiment_volatility(PRODUCT_ID)
        assert result is None

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_stable_sentiment_low_volatility(self, mock_select):
        mock_select.return_value.where.return_value.order_by.return_value.limit.return_value = MagicMock()
        sentiments = [Decimal("0.5") for _ in range(10)]  # the scores fetched (compound_score)
        db = make_async_db(sentiments)
        calc = ConfidenceCalculator(db=db)
        result = await calc._calculate_sentiment_volatility(PRODUCT_ID)
        assert result == Decimal("0.00")

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_volatile_sentiment_high_volatility(self, mock_select):
        mock_select.return_value.where.return_value.order_by.return_value.limit.return_value = MagicMock()
        sentiments = [Decimal("-1"), Decimal("1"), Decimal("-1"), Decimal("1"), Decimal("-1")]
        db = make_async_db(sentiments)
        calc = ConfidenceCalculator(db=db)
        result = await calc._calculate_sentiment_volatility(PRODUCT_ID)
        assert result > Decimal("0.10")

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_capped_at_050(self, mock_select):
        mock_select.return_value.where.return_value.order_by.return_value.limit.return_value = MagicMock()
        sentiments = [Decimal("-1"), Decimal("1"), Decimal("-1"), Decimal("1"), Decimal("-1"), Decimal("1")]
        db = make_async_db(sentiments)
        calc = ConfidenceCalculator(db=db)
        result = await calc._calculate_sentiment_volatility(PRODUCT_ID)
        assert result <= Decimal("0.50")


# ============================================================
# 9. calculate() — Overall Pipeline
# ============================================================


class TestCalculateOverall:
    @pytest.mark.asyncio
    async def test_returns_decimal(self):
        calc = ConfidenceCalculator()
        signals = make_signals()
        result = await calc.calculate(signals, {})
        assert isinstance(result, Decimal)

    @pytest.mark.asyncio
    async def test_rounded_to_two_decimals(self):
        calc = ConfidenceCalculator()
        signals = make_signals()
        result = await calc.calculate(signals, {})
        assert result == result.quantize(Decimal("0.01"))

    @pytest.mark.asyncio
    async def test_clamped_between_0_and_1(self):
        calc = ConfidenceCalculator()
        signals = make_signals()
        result = await calc.calculate(signals, {})
        assert Decimal("0.0") <= result <= Decimal("1.0")

    @pytest.mark.asyncio
    async def test_high_data_high_confidence(self):
        calc = ConfidenceCalculator()
        signals = make_signals(
            mention_count_24h=200,
            sentiment_score=Decimal("0.8"),
            sentiment_change_24h=Decimal("0.2"),
            competitor_prices={COMP_A: Decimal("99"), COMP_B: Decimal("95"), COMP_C: Decimal("105")},
        )
        impacts = make_impacts_all_positive()
        result = await calc.calculate(signals, impacts, "sentiment_threshold")
        assert result > Decimal("0.5")

    @pytest.mark.asyncio
    async def test_no_data_low_confidence(self):
        calc = ConfidenceCalculator()
        signals = make_signals()
        result = await calc.calculate(signals, {})
        assert result <= Decimal("0.5")

    def test_weighted_formula(self):
        """Verify the 5-factor weighted average (ConfidenceScores.overall, behind calculate())."""
        # All 1.0 × weights sum = 1.0
        assert ConfidenceScores(*(Decimal("1.0"),) * 5).overall == Decimal("1.00")
        # 0.4*0.25 + 0.5*0.25 + 1.0*0.15 + 0.5*0.15 + 0.5*0.20 = 0.55
        scores = ConfidenceScores(Decimal("0.4"), Decimal("0.5"), Decimal("1.0"), Decimal("0.5"), Decimal("0.5"))
        assert scores.overall == Decimal("0.55")

    def test_weights_sum_to_one(self):
        """0.25 + 0.25 + 0.15 + 0.15 + 0.20 = 1.00."""
        total = Decimal("0.25") + Decimal("0.25") + Decimal("0.15") + Decimal("0.15") + Decimal("0.20")
        assert total == Decimal("1.00")
        assert sum(confidence_module.WEIGHTS.values()) == Decimal("1.00")

    def test_all_zeros_gives_zero(self):
        assert ConfidenceScores(*(Decimal("0.0"),) * 5).overall == Decimal("0.00")

    @staticmethod
    def _perfect_components(calc):
        calc._score_data_quality = MagicMock(return_value=Decimal("1.0"))
        calc._score_signal_agreement = MagicMock(return_value=Decimal("1.0"))
        calc._score_impact_agreement = MagicMock(return_value=Decimal("1.0"))
        calc._score_rule_confidence = MagicMock(return_value=Decimal("1.0"))
        calc._score_historical_accuracy = AsyncMock(return_value=Decimal("1.0"))
        calc.measure_volatility = AsyncMock(return_value=Volatility(price=Decimal("0.01")))

    @pytest.mark.asyncio
    async def test_live_mode_weighs_the_five_session_backed_components(self, monkeypatch):
        monkeypatch.setattr(confidence_module, "CONFIDENCE_HISTORY_MODE", "live")
        calc = ConfidenceCalculator(db=MagicMock())
        self._perfect_components(calc)

        result = await calc.calculate(make_signals(), {}, "time_based", user_id=USER_ID, product_id=PRODUCT_ID)

        assert result == Decimal("1.00")
        calc._score_historical_accuracy.assert_awaited_once_with("time_based", USER_ID)
        calc.measure_volatility.assert_awaited_once_with(PRODUCT_ID, user_id=USER_ID)

    @pytest.mark.asyncio
    async def test_shadow_mode_keeps_history_and_stability_neutral(self, monkeypatch):
        """Shadow mode (the default): the confidence of before, whatever was read (BUG-325)."""
        monkeypatch.setattr(confidence_module, "CONFIDENCE_HISTORY_MODE", "shadow")
        calc = ConfidenceCalculator(db=MagicMock())
        self._perfect_components(calc)

        result = await calc.calculate(make_signals(), {}, "time_based", user_id=USER_ID, product_id=PRODUCT_ID)

        # 0.25 + 0.25 + 0.15 + 0.5*0.15 + 0.5*0.20 = 0.825 → 0.82
        assert result == Decimal("0.82")


# ============================================================
# 10. get_confidence_breakdown
# ============================================================


class TestGetConfidenceBreakdown:
    @pytest.mark.asyncio
    async def test_returns_dict(self):
        calc = ConfidenceCalculator()
        signals = make_signals()
        result = await calc.get_confidence_breakdown(signals, {})
        assert isinstance(result, dict)

    @pytest.mark.asyncio
    async def test_has_overall_key(self):
        calc = ConfidenceCalculator()
        result = await calc.get_confidence_breakdown(make_signals(), {})
        assert "overall" in result

    @pytest.mark.asyncio
    async def test_has_components_key(self):
        calc = ConfidenceCalculator()
        result = await calc.get_confidence_breakdown(make_signals(), {})
        assert "components" in result

    @pytest.mark.asyncio
    async def test_components_has_all_five_factors(self):
        calc = ConfidenceCalculator()
        result = await calc.get_confidence_breakdown(make_signals(), {})
        components = result["components"]
        expected = {
            "data_quality",
            "signal_agreement",
            "rule_confidence",
            "historical_accuracy",
            "market_stability",
        }
        assert set(components.keys()) == expected

    @pytest.mark.asyncio
    async def test_each_component_has_score_and_weight(self):
        calc = ConfidenceCalculator()
        result = await calc.get_confidence_breakdown(make_signals(), {})
        for key, comp in result["components"].items():
            assert "score" in comp
            assert "weight" in comp

    @pytest.mark.asyncio
    async def test_data_quality_has_factors(self):
        calc = ConfidenceCalculator()
        signals = make_signals(
            mention_count_24h=50,
            sentiment_score=Decimal("0.5"),
            competitor_prices={COMP_A: Decimal("99")},
        )
        result = await calc.get_confidence_breakdown(signals, {})
        factors = result["components"]["data_quality"]["factors"]
        assert factors["mention_count_24h"] == 50
        assert factors["has_sentiment"] is True
        assert factors["competitor_count"] == 1

    @pytest.mark.asyncio
    async def test_rule_confidence_includes_rule_type(self):
        calc = ConfidenceCalculator()
        result = await calc.get_confidence_breakdown(make_signals(), {}, triggered_rule_type="sentiment_threshold")
        assert result["components"]["rule_confidence"]["rule_type"] == "sentiment_threshold"

    @pytest.mark.asyncio
    async def test_volatility_none_without_db(self):
        calc = ConfidenceCalculator(db=None)
        result = await calc.get_confidence_breakdown(make_signals(), {}, product_id=PRODUCT_ID)
        assert result["components"]["market_stability"]["price_volatility"] is None
        assert result["components"]["market_stability"]["sentiment_volatility"] is None

    @staticmethod
    def _measured(calc):
        calc._calculate_price_volatility = AsyncMock(return_value=Decimal("0.08"))
        calc._calculate_sentiment_volatility = AsyncMock(return_value=Decimal("0.04"))

    @pytest.mark.asyncio
    async def test_volatility_present_with_db(self, monkeypatch):
        """Live mode: the breakdown is the session-backed one, with the measured volatility."""
        monkeypatch.setattr(confidence_module, "CONFIDENCE_HISTORY_MODE", "live")
        calc = ConfidenceCalculator(db=MagicMock())
        self._measured(calc)

        result = await calc.get_confidence_breakdown(make_signals(), {}, user_id=USER_ID, product_id=PRODUCT_ID)

        stability = result["components"]["market_stability"]
        assert stability["price_volatility"] == 0.08
        assert stability["sentiment_volatility"] == 0.04
        # combined 0.08*0.6 + 0.04*0.4 = 0.064 → 1.0 - 0.7*(0.014/0.10) = 0.902 → 0.90
        assert stability["score"] == 0.9

    @pytest.mark.asyncio
    async def test_shadow_breakdown_is_the_one_of_before(self, monkeypatch):
        """
        Shadow mode: the stored breakdown is the one of before (neutral stability, no figures);
        the measured volatility is in the shadow record (BUG-325).
        """
        monkeypatch.setattr(confidence_module, "CONFIDENCE_HISTORY_MODE", "shadow")
        calc = ConfidenceCalculator(db=MagicMock())
        self._measured(calc)

        breakdown = await calc.get_confidence_breakdown(make_signals(), {}, user_id=USER_ID, product_id=PRODUCT_ID)
        evaluation = await calc.evaluate(make_signals(), {}, user_id=USER_ID, product_id=PRODUCT_ID)

        assert breakdown["components"]["market_stability"] == {
            "score": 0.5,
            "weight": 0.2,
            "price_volatility": None,
            "sentiment_volatility": None,
        }
        assert breakdown == evaluation.breakdown()
        shadow_stability = evaluation.shadow()["components"]["market_stability"]
        assert (shadow_stability["score"], shadow_stability["price_volatility"]) == (0.9, 0.08)

    @pytest.mark.asyncio
    async def test_overall_matches_calculate(self):
        calc = ConfidenceCalculator()
        signals = make_signals(mention_count_24h=50, sentiment_score=Decimal("0.5"))
        impacts = make_impacts_all_positive()
        breakdown = await calc.get_confidence_breakdown(signals, impacts)
        direct = await calc.calculate(signals, impacts)
        assert abs(breakdown["overall"] - float(direct)) < 0.01
