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
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_recommendation import RecommendationStatus
from models.pricing_rule import PricingRule
from models.recommendation_outcome import OutcomeLabel, RecommendationOutcome
from tests.test_price_kept_once_the_stores_have_it import (  # noqa: F401  fixtures and helpers
    _mock_core_config,
    _mock_core_logging,
    a_shop,
    another_product,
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


async def outcomes(shop, *results, rule_id=None, revenue="10.00", **fields):
    """One outcome of the rule (by default the shop's) for each (label, score)."""
    for label, score in results:
        recommendation_id = await shop.recommendation(RecommendationStatus.APPLIED)
        async with shop.sessions() as db:
            rule = await db.get(PricingRule, rule_id or shop.rule_id)
            db.add(
                RecommendationOutcome(
                    recommendation_id=recommendation_id,
                    user_id=shop.user_id,
                    rule_id=rule.id,
                    rule_type=rule.rule_type.value,
                    price_before=Decimal("40.00"),
                    price_after=Decimal("39.20"),
                    price_change_percent=Decimal("-2.00"),
                    revenue_change=Decimal(revenue),
                    outcome_label=label,
                    outcome_score=Decimal(score),
                    original_confidence=Decimal("0.80"),
                    **{"product_id": shop.product_id, "price_applied_at": datetime.now(UTC), **fields},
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


async def measured(shop, before, after_7_days, **fields):
    """An applied price's outcome as the measurement task leaves it: no revenue_change (BUG-1158)."""
    fields = {"measurement_window_hours": 168, **fields}
    await outcomes(
        shop, NO_RESULT, revenue="0", revenue_before=Decimal(before), revenue_7d_after=Decimal(after_7_days), **fields
    )


def revenue(figures):
    return [(each["total_revenue_impact"], each["avg_revenue_change_percent"]) for each in figures]


async def test_the_revenue_impact_is_what_the_task_measured(app, sessions):
    """The 7 days after each change less the 7 days before: it was 0.00 for every merchant (BUG-1158)."""
    shop = await a_shop(sessions)
    await shop.rule()
    await measured(shop, "100.00", "130.00", price_applied_at=datetime.now(UTC) - timedelta(days=20))
    await measured(shop, "80.00", "60.00", price_applied_at=datetime.now(UTC) - timedelta(days=10))
    await outcomes(shop, NO_RESULT, revenue="0", measurement_window_hours=0)  # applied, not measured yet

    stats, rule = await figures(app, shop)

    assert revenue((stats, rule)) == [(Decimal("10.00"), Decimal("2.50"))] * 2
    assert stats["by_rule_type"]["time_based"]["revenue_impact"] == 10.0


async def test_the_same_sales_count_once_when_the_price_changed_every_day(app, sessions):
    """The changes of days 0 to 6 share most of the 7 days after them: +30.00, not seven times that."""
    shop = await a_shop(sessions)
    await shop.rule()
    start = datetime.now(UTC) - timedelta(days=20)
    for day in (3, 0, 1, 2, 4, 5, 6):
        await measured(shop, "100.00", "130.00", price_applied_at=start + timedelta(days=day))
    await measured(shop, "130.00", "140.00", price_applied_at=start + timedelta(days=7))

    assert revenue(await figures(app, shop)) == [(Decimal("40.00"), Decimal("18.85"))] * 2


async def test_a_product_that_sold_nothing_before_counts_with_its_sales_and_no_percentage(app, sessions):
    shop = await a_shop(sessions)
    await shop.rule()
    await measured(shop, "0", "40.00")

    assert revenue(await figures(app, shop)) == [(Decimal("40.00"), None)] * 2


async def test_periods_of_another_length_are_made_equal(app, sessions):
    """record_outcome's 48 hours, in which 20.00 came in, are 70.00 in 7 days."""
    shop = await a_shop(sessions)
    await shop.rule()
    await measured(shop, "20.00", "105.00", measurement_window_hours=48)

    assert revenue(await figures(app, shop)) == [(Decimal("35.00"), Decimal("50.00"))] * 2


@pytest.mark.parametrize("fields", [{"measurement_window_hours": 0}, {"measurement_window_hours": 168}])
async def test_there_is_no_revenue_impact_while_nothing_is_measured(app, sessions, fields):
    """Not 0.00, which says that the prices changed nothing. With 168: its sales could not be read afterwards."""
    shop = await a_shop(sessions)
    await shop.rule()
    assert revenue(await figures(app, shop)) == [(None, None)] * 2  # no outcome at all
    await outcomes(shop, NO_RESULT, revenue="0", **fields)

    stats, rule = await figures(app, shop)

    assert revenue((stats, rule)) == [(None, None)] * 2
    assert stats["by_rule_type"]["time_based"]["revenue_impact"] == 0


async def sells_in(shop, product_id, currency):
    """Link the product to a store of its own that sells in the currency."""
    now, store_id = datetime.now(UTC), uuid4()
    await shop.add(
        Integration(
            id=store_id,
            user_id=shop.user_id,
            platform=EcommercePlatform.WOOCOMMERCE,
            store_url=f"https://{store_id.hex}.example",
            status=IntegrationStatus.ACTIVE,
            access_token_encrypted=b"fake-encrypted-token",
            settings={"store_currency": currency},
            created_at=now,
            updated_at=now,
        ),
        ProductIntegrationLink(
            product_id=product_id, integration_id=store_id, external_product_id="9", created_at=now, updated_at=now
        ),
    )


@pytest.mark.parametrize(("other", "total"), [("EUR", None), ("USD", Decimal("60.00"))])
async def test_dollars_and_euros_have_no_sum(app, sessions, other, total):
    """Two products, each in a store of its own (BUG-1164). The average in percent needs no currency."""
    shop = await a_shop(sessions)
    await shop.rule()
    second = await another_product(shop)
    await sells_in(shop, shop.product_id, "USD")
    await sells_in(shop, second, other)
    await measured(shop, "100.00", "130.00")
    await outcomes(shop, NO_RESULT, revenue="0", measurement_window_hours=0, product_id=second)  # not measured yet

    assert revenue(await figures(app, shop)) == [(Decimal("30.00"), Decimal("30.00"))] * 2

    await measured(shop, "100.00", "130.00", product_id=second)

    assert revenue(await figures(app, shop)) == [(total, Decimal("30.00"))] * 2
