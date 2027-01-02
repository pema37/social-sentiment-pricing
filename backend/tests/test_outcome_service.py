# backend/tests/test_outcome_service.py
"""
Tests for OutcomeService — records and analyzes recommendation outcomes.

Total: ~24 tests
"""

import math
import sys
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

# === Minimal isolation — only mock db.session ===
if "db.session" not in sys.modules:
    sys.modules["db.session"] = MagicMock()

import pytest

from models.price_recommendation import RecommendationStatus

# Import real enums — these work fine
from models.recommendation_outcome import OutcomeLabel, RecommendationOutcome

SERVICE_PATH = "services.pricing.outcome_service"


# We need a fake class that stores kwargs as attributes
# AND has class-level column mocks for SQLAlchemy query building
class _FakeOutcome:
    # Class-level attributes for SQLAlchemy query building
    recommendation_id = MagicMock()
    user_id = MagicMock()
    product_id = MagicMock()
    rule_id = MagicMock()
    rule_type = MagicMock()
    outcome_label = MagicMock()
    # created_at needs comparison operators for >= cutoff queries
    created_at = MagicMock()
    try:
        created_at.__ge__ = MagicMock(return_value=MagicMock())
        created_at.__le__ = MagicMock(return_value=MagicMock())
        created_at.__gt__ = MagicMock(return_value=MagicMock())
        created_at.__lt__ = MagicMock(return_value=MagicMock())
        created_at.desc = MagicMock(return_value=MagicMock())
    except (AttributeError, TypeError):
        pass  # Real SQLAlchemy model — operators already work

    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


from services.pricing.outcome_service import OutcomeService


@pytest.fixture(autouse=True)
def _fake_outcome_model():
    """
    Make the service construct _FakeOutcome instead of the real SQLModel class,
    for the tests in this file only.

    This used to be a module-level patch(...).start() that was never stopped, which
    left the fake class on the shared service module for every test file that ran
    afterwards (their real queries then failed with "Column expression ... expected,
    got _FakeOutcome" unless something else happened to have mocked select()).
    """
    with patch(f"{SERVICE_PATH}.RecommendationOutcome", _FakeOutcome):
        yield


# ============================================================
# Helpers
# ============================================================

USER_ID = uuid4()
REC_ID = uuid4()
PRODUCT_ID = uuid4()
RULE_ID = uuid4()


def make_mock_db():
    db = AsyncMock()
    db.execute = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.get = AsyncMock(return_value=None)
    return db


def make_recommendation(
    status=None,
    user_id=None,
    product_id=None,
    current_price=Decimal("100.00"),
    recommended_price=Decimal("110.00"),
    change_percent=Decimal("10.00"),
    confidence_score=Decimal("0.85"),
    triggered_rule_id=None,
    applied_at=None,
):
    rec = MagicMock()
    rec.id = REC_ID
    rec.user_id = user_id or USER_ID
    rec.product_id = product_id or PRODUCT_ID
    rec.status = status if status is not None else RecommendationStatus.APPLIED
    rec.current_price = current_price
    rec.recommended_price = recommended_price
    rec.change_percent = change_percent
    rec.confidence_score = confidence_score
    rec.triggered_rule_id = triggered_rule_id
    rec.applied_at = applied_at or datetime(2026, 1, 1, 12, 0)
    return rec


# ============================================================
# 1. Initialization & Constants
# ============================================================


class TestOutcomeServiceInit:
    def test_stores_db(self):
        db = make_mock_db()
        svc = OutcomeService(db)
        assert svc.db is db

    def test_thresholds(self):
        assert OutcomeService.POSITIVE_THRESHOLD == Decimal("0.02")
        assert OutcomeService.NEGATIVE_THRESHOLD == Decimal("-0.02")
        assert OutcomeService.BEYOND_CHANCE == Decimal("1.64")


# ============================================================
# 2. _calculate_outcome
# ============================================================


class TestCalculateOutcome:
    def setup_method(self):
        self.svc = OutcomeService(make_mock_db())

    def test_positive_outcome(self):
        score, label = self.svc._calculate_outcome(
            Decimal("10000"),
            Decimal("12000"),
            500,
            550,
            Decimal("5"),
        )
        assert score > Decimal("0")
        assert label == OutcomeLabel.POSITIVE

    def test_negative_outcome(self):
        score, label = self.svc._calculate_outcome(
            Decimal("10000"),
            Decimal("8000"),
            500,
            400,
            Decimal("5"),
        )
        assert score < Decimal("0")
        assert label == OutcomeLabel.NEGATIVE

    def test_neutral_outcome(self):
        _score, label = self.svc._calculate_outcome(
            Decimal("20000000"),
            Decimal("20100000"),
            1_000_000,
            1_000_000,
            Decimal("5"),
        )
        assert label == OutcomeLabel.NEUTRAL

    @pytest.mark.parametrize(
        ("before", "after", "price_factor", "label"),
        [
            (3, 5, "1", OutcomeLabel.INCONCLUSIVE),
            (10, 6, "1.1", OutcomeLabel.INCONCLUSIVE),
            (20, 24, "0.9", OutcomeLabel.INCONCLUSIVE),
            (30, 21, "1", OutcomeLabel.INCONCLUSIVE),
            (100, 100, "1.1", OutcomeLabel.INCONCLUSIVE),  # 10% more revenue, but 100 sales vary by more
            (3, 0, "1", OutcomeLabel.NEGATIVE),
            (10, 20, "1", OutcomeLabel.POSITIVE),
            (30, 16, "1", OutcomeLabel.NEGATIVE),
            (400, 360, "1.5", OutcomeLabel.POSITIVE),  # fewer sales, but far more revenue
        ],
    )
    def test_a_verdict_needs_more_than_chance_explains(self, before, after, price_factor, label):
        revenue = Decimal(after) * 20 * Decimal(price_factor)

        score, found = self.svc._calculate_outcome(Decimal(before) * 20, revenue, before, after, Decimal("5"))

        assert found == label
        assert (score == 0) == (label == OutcomeLabel.INCONCLUSIVE)

    @pytest.mark.parametrize("a_week", [5, 10, 30])
    def test_a_price_change_that_changes_nothing_seldom_gets_a_verdict(self, a_week):
        """Every pair of weeks, by how likely it is when `a_week` are sold on average in both. It was 9 of 10 (BUG-741)."""
        weeks = range(4 * a_week + 10)
        likely = [math.exp(n * math.log(a_week) - a_week - math.lgamma(n + 1)) for n in weeks]

        verdicts = sum(
            likely[before] * likely[after]
            for before in weeks
            for after in weeks
            if self.svc._calculate_outcome(Decimal(before), Decimal(after), before, after, Decimal("0"))[1]
            != OutcomeLabel.INCONCLUSIVE
        )

        assert 0.02 < verdicts < 0.13

    def test_a_short_time_before_says_less(self):
        """Two days' sales that stand for a week vary by more than a week's."""
        weeks = (Decimal("2100"), Decimal("1970"), 2100, 1970, Decimal("5"))

        assert self.svc._calculate_outcome(*weeks)[1] == OutcomeLabel.NEGATIVE
        assert self.svc._calculate_outcome(*weeks, Decimal("3.5"))[1] == OutcomeLabel.INCONCLUSIVE

    def test_inconclusive_low_data(self):
        score, label = self.svc._calculate_outcome(
            Decimal("50"),
            Decimal("60"),
            2,
            2,
            Decimal("5"),
        )
        assert label == OutcomeLabel.INCONCLUSIVE
        assert score == Decimal("0")

    def test_score_clamped_to_range(self):
        score, _ = self.svc._calculate_outcome(
            Decimal("100"),
            Decimal("1000"),
            10,
            100,
            Decimal("5"),
        )
        assert Decimal("-1") <= score <= Decimal("1")

    def test_zero_revenue_before(self):
        score, _ = self.svc._calculate_outcome(
            Decimal("0"),
            Decimal("500"),
            0,
            10,
            Decimal("5"),
        )
        assert score > Decimal("0")

    def test_zero_both(self):
        _score, label = self.svc._calculate_outcome(
            Decimal("0"),
            Decimal("0"),
            0,
            0,
            Decimal("5"),
        )
        assert label == OutcomeLabel.INCONCLUSIVE

    def test_revenue_weighted_more_than_units(self):
        score, _ = self.svc._calculate_outcome(
            Decimal("10000"),
            Decimal("12000"),
            1000,
            900,
            Decimal("10"),
        )
        assert score > Decimal("0")


# ============================================================
# 3. record_outcome
# ============================================================


class TestRecordOutcome:
    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_recommendation_not_found(self, mock_select):
        db = make_mock_db()
        db.get.return_value = None
        svc = OutcomeService(db)

        with pytest.raises(ValueError, match="Recommendation not found"):
            await svc.record_outcome(
                REC_ID,
                USER_ID,
                10,
                50,
                Decimal("1000"),
                12,
                55,
                Decimal("1100"),
            )

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_wrong_user_rejected(self, mock_select):
        db = make_mock_db()
        rec = make_recommendation(user_id=uuid4())
        db.get.return_value = rec
        svc = OutcomeService(db)

        with pytest.raises(ValueError, match="Recommendation not found"):
            await svc.record_outcome(
                REC_ID,
                USER_ID,
                10,
                50,
                Decimal("1000"),
                12,
                55,
                Decimal("1100"),
            )

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_not_applied_rejected(self, mock_select):
        db = make_mock_db()
        rec = make_recommendation(status=RecommendationStatus.PENDING)
        db.get.return_value = rec
        svc = OutcomeService(db)

        with pytest.raises(ValueError, match="not applied"):
            await svc.record_outcome(
                REC_ID,
                USER_ID,
                10,
                50,
                Decimal("1000"),
                12,
                55,
                Decimal("1100"),
            )

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_duplicate_outcome_rejected(self, mock_select):
        db = make_mock_db()
        rec = make_recommendation()
        db.get.return_value = rec

        mock_chain = MagicMock()
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        mock_result = MagicMock()
        mock_result.scalars.return_value.first.return_value = MagicMock()
        db.execute.return_value = mock_result
        svc = OutcomeService(db)

        with pytest.raises(ValueError, match="already recorded"):
            await svc.record_outcome(
                REC_ID,
                USER_ID,
                10,
                50,
                Decimal("1000"),
                12,
                55,
                Decimal("1100"),
            )

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_successful_record(self, mock_select):
        db = make_mock_db()
        rec = make_recommendation()
        db.get.side_effect = [rec, None]

        mock_chain = MagicMock()
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        mock_result = MagicMock()
        mock_result.scalars.return_value.first.return_value = None
        db.execute.return_value = mock_result

        svc = OutcomeService(db)
        outcome = await svc.record_outcome(
            REC_ID,
            USER_ID,
            10,
            50,
            Decimal("1000"),
            12,
            55,
            Decimal("1100"),
        )

        db.add.assert_called_once()
        db.commit.assert_called_once()
        assert outcome.revenue_change == Decimal("100")

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_revenue_change_percent_calculated(self, mock_select):
        db = make_mock_db()
        rec = make_recommendation()
        db.get.side_effect = [rec, None]

        mock_chain = MagicMock()
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        mock_result = MagicMock()
        mock_result.scalars.return_value.first.return_value = None
        db.execute.return_value = mock_result

        svc = OutcomeService(db)
        outcome = await svc.record_outcome(
            REC_ID,
            USER_ID,
            10,
            50,
            Decimal("1000"),
            12,
            55,
            Decimal("1100"),
        )
        assert outcome.revenue_change_percent == Decimal("10.00")


# ============================================================
# 4. get_outcomes
# ============================================================


class TestGetOutcomes:
    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_returns_list(self, mock_select):
        db = make_mock_db()
        mock_chain = MagicMock()
        mock_chain.where.return_value = mock_chain
        mock_chain.order_by.return_value = mock_chain
        mock_chain.offset.return_value = mock_chain
        mock_chain.limit.return_value = mock_chain
        mock_select.return_value = mock_chain

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [MagicMock(), MagicMock()]
        db.execute.return_value = mock_result

        svc = OutcomeService(db)
        result = await svc.get_outcomes(USER_ID)
        assert len(result) == 2

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_empty_results(self, mock_select):
        db = make_mock_db()
        mock_chain = MagicMock()
        mock_chain.where.return_value = mock_chain
        mock_chain.order_by.return_value = mock_chain
        mock_chain.offset.return_value = mock_chain
        mock_chain.limit.return_value = mock_chain
        mock_select.return_value = mock_chain

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        db.execute.return_value = mock_result

        svc = OutcomeService(db)
        result = await svc.get_outcomes(USER_ID)
        assert result == []


# ============================================================
# 5. get_rule_performance
# ============================================================


class TestGetRulePerformance:
    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_rule_not_found(self, mock_select):
        db = make_mock_db()
        db.get.return_value = None
        svc = OutcomeService(db)

        with pytest.raises(ValueError, match="Rule not found"):
            await svc.get_rule_performance(RULE_ID, USER_ID)

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_wrong_user_rule(self, mock_select):
        db = make_mock_db()
        rule = MagicMock()
        rule.user_id = uuid4()
        db.get.return_value = rule
        svc = OutcomeService(db)

        with pytest.raises(ValueError, match="Rule not found"):
            await svc.get_rule_performance(RULE_ID, USER_ID)

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_no_outcomes(self, mock_select):
        db = make_mock_db()
        rule = MagicMock()
        rule.user_id = USER_ID
        rule.name = "Test Rule"
        rule.rule_type = MagicMock()
        rule.rule_type.value = "sentiment"
        db.get.return_value = rule

        mock_chain = MagicMock()
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        db.execute.return_value = mock_result

        svc = OutcomeService(db)
        result = await svc.get_rule_performance(RULE_ID, USER_ID)
        assert result["total_outcomes"] == 0
        assert result["success_rate"] == Decimal("0")

    @pytest.mark.asyncio
    @patch(f"{SERVICE_PATH}.select")
    async def test_with_outcomes(self, mock_select):
        db = make_mock_db()
        rule = MagicMock()
        rule.user_id = USER_ID
        rule.name = "Sentiment Rule"
        rule.rule_type = MagicMock()
        rule.rule_type.value = "sentiment"
        db.get.return_value = rule

        mock_chain = MagicMock()
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        o1 = MagicMock()
        o1.outcome_label = OutcomeLabel.POSITIVE
        o1.outcome_score = Decimal("0.5")
        o1.revenue_change_percent = Decimal("10.00")
        o1.revenue_change = Decimal("100")
        o1.revenue_7d_after = None
        o1.price_applied_at = datetime(2026, 1, 1)
        o1.original_confidence = Decimal("0.85")

        o2 = MagicMock()
        o2.outcome_label = OutcomeLabel.NEGATIVE
        o2.outcome_score = Decimal("-0.3")
        o2.revenue_change_percent = Decimal("-5.00")
        o2.revenue_change = Decimal("-50")
        o2.revenue_7d_after = None
        o2.price_applied_at = datetime(2026, 1, 2)
        o2.original_confidence = Decimal("0.70")

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [o1, o2]
        db.execute.return_value = mock_result

        svc = OutcomeService(db)
        result = await svc.get_rule_performance(RULE_ID, USER_ID)
        assert result["total_outcomes"] == 2
        assert result["positive_outcomes"] == 1
        assert result["negative_outcomes"] == 1
        assert (result["total_revenue_impact"], result["avg_revenue_change_percent"]) == (50, Decimal("2.50"))


# ============================================================
# 6. get_historical_accuracy_for_rule_type
# ============================================================


class TestGetHistoricalAccuracy:
    """What the query counts is in test_r3b_confidence_history.py, which runs it on a database."""

    @pytest.fixture(autouse=True)
    def _real_outcome_model(self, _fake_outcome_model):
        with patch(f"{SERVICE_PATH}.RecommendationOutcome", RecommendationOutcome):
            yield

    @staticmethod
    async def _accuracy(labelled: int, positive: int):
        db = make_mock_db()
        db.execute.return_value = MagicMock(one=MagicMock(return_value=(labelled, positive)))
        rate = await OutcomeService(db).get_historical_accuracy_for_rule_type(USER_ID, "sentiment")
        return rate, db

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("labelled", "positive", "expected"),
        [(0, 0, "0.5"), (4, 4, "0.5"), (5, 0, "0.00"), (10, 7, "0.70"), (3, 1, "0.5"), (7, 2, "0.29"), (9, 9, "1.00")],
    )
    async def test_rate(self, labelled, positive, expected):
        rate, _ = await self._accuracy(labelled, positive)
        assert rate == Decimal(expected)

    @pytest.mark.asyncio
    async def test_the_database_counts(self):
        """No row of an outcome is read, and none of its evidence (BUG-908)."""
        _, db = await self._accuracy(5, 5)
        [[statement]] = [call.args for call in db.execute.await_args_list]
        assert {column.type.python_type for column in statement.selected_columns} == {int}
        assert "evidence" not in str(statement)
