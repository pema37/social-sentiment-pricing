"""
The success rates and average scores of a merchant's outcomes go by those that have a result
(BUG-1099, 2026-12-29).

An outcome that was rejected, is not measured yet or had too few sales is "inconclusive", with the
score 0. The merchant's overall success rate left those out. The average score beside it on the
dashboard took them for zeros, and so did the averages of the best and worst rules; a rule's and a rule
type's success rate took them for failures. Every other rate goes by the conclusive ones
(outcome_benchmarks.py, get_historical_accuracy_for_rule_type).

On the databases of tests/test_price_kept_once_the_stores_have_it.py.
"""

# ruff: noqa: F811

import importlib
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from models.price_recommendation import RecommendationStatus
from models.pricing_rule import PricingRule
from models.recommendation_outcome import OutcomeLabel, RecommendationOutcome
from tests.test_price_kept_once_the_stores_have_it import (  # noqa: F401  fixtures and helpers
    _mock_core_config,
    _mock_core_logging,
    a_shop,
    app,
    database,
    no_store_reads,
    postgres,
    price_events,
    sessions,
    sqlite,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]

NO_RESULT = (OutcomeLabel.INCONCLUSIVE, "0")


async def outcomes(shop, *results, rule_id=None, revenue="10.00"):
    """One outcome of the rule (by default the shop's) for each (label, score)."""
    for label, score in results:
        recommendation_id = await shop.recommendation(RecommendationStatus.APPLIED)
        async with shop.sessions() as db:
            rule = await db.get(PricingRule, rule_id or shop.rule_id)
            db.add(
                RecommendationOutcome(
                    recommendation_id=recommendation_id,
                    user_id=shop.user_id,
                    product_id=shop.product_id,
                    rule_id=rule.id,
                    rule_type=rule.rule_type.value,
                    price_before=Decimal("40.00"),
                    price_after=Decimal("39.20"),
                    price_change_percent=Decimal("-2.00"),
                    revenue_change=Decimal(revenue),
                    outcome_label=label,
                    outcome_score=Decimal(score),
                    original_confidence=Decimal("0.80"),
                    price_applied_at=datetime.now(UTC),
                )
            )
            await db.commit()


async def figures(app, shop):
    """(the merchant's figures, those of the shop's rule)"""
    service = importlib.import_module("services.pricing.outcome_service").OutcomeService
    async with shop.sessions() as db:
        return await service(db).get_accuracy_stats(shop.user_id), await service(db).get_rule_performance(
            shop.rule_id, shop.user_id
        )


async def test_outcomes_without_a_result_change_no_rate_and_no_average(app, sessions):
    shop = await a_shop(sessions)
    await shop.rule()
    await outcomes(
        shop, (OutcomeLabel.POSITIVE, "0.60"), (OutcomeLabel.NEGATIVE, "-0.20"), NO_RESULT, NO_RESULT, NO_RESULT
    )

    stats, rule = await figures(app, shop)

    assert (rule["total_outcomes"], rule["positive_outcomes"], rule["negative_outcomes"]) == (5, 1, 1)
    assert (rule["success_rate"], rule["avg_outcome_score"]) == (Decimal("50.00"), Decimal("0.20"))
    assert (stats["total_outcomes"], stats["inconclusive_count"]) == (5, 3)
    assert (stats["overall_success_rate"], stats["avg_outcome_score"]) == (Decimal("50.00"), Decimal("0.20"))
    assert stats["by_rule_type"] == {
        "time_based": {"count": 5, "positive": 1, "inconclusive": 3, "revenue_impact": 50.0, "success_rate": 50.0}
    }
    [best] = stats["top_performing_rules"]
    assert (best["rule_id"], best["avg_score"], best["outcome_count"]) == (str(shop.rule_id), 0.2, 2)


async def test_a_rule_without_a_result_is_neither_good_nor_bad(app, sessions):
    shop = await a_shop(sessions)
    await shop.rule()
    await outcomes(shop, NO_RESULT, NO_RESULT)

    stats, rule = await figures(app, shop)

    assert (rule["total_outcomes"], rule["success_rate"], rule["avg_outcome_score"]) == (2, 0, 0)
    assert (stats["total_outcomes"], stats["inconclusive_count"]) == (2, 2)
    assert (stats["overall_success_rate"], stats["avg_outcome_score"]) == (0, 0)
    of_type = stats["by_rule_type"]["time_based"]  # its count tells this 0 from "none succeeded"
    assert (of_type["success_rate"], of_type["count"], of_type["inconclusive"]) == (0, 2, 2)
    assert (stats["top_performing_rules"], stats["worst_performing_rules"]) == ([], [])
