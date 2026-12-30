"""
A recommendation that ran out unanswered leaves an outcome, "expired" (BUG-925, 2026-12-29).

Until then only an answered one did, so the learning jobs saw what a merchant rejects and never what
a merchant leaves lying. The merchant's own list and figures leave these outcomes out: they soon
outnumber the others and have nothing to show. And the reason of a rejection is read where it is
stored, on the recommendation: the function that returns the reasons returned everything but them.

The outcomes are written after the commit that expires the recommendations, a batch at a time: no
merchant who deletes a rule or a product meets a lock of the job or a row it has just added, and a run
makes up for what the one before could not write.

On a real AsyncSession, on the databases of tests/test_price_kept_once_the_stores_have_it.py: SQLite,
and the local PostgreSQL of DATABASE_URL, where a failed statement ends a transaction.
"""

# ruff: noqa: F811

import asyncio
import importlib
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlmodel import select

from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from schemas.common import PaginationParams
from tests.test_price_kept_once_the_stores_have_it import (  # noqa: F401  fixtures and helpers
    _mock_core_config,
    _mock_core_logging,
    a_shop,
    app,
    database,
    expire,
    no_store_reads,
    postgres,
    price_events,
    sessions,
    sqlite,
    stores,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]

PENDING, APPLIED = RecommendationStatus.PENDING, RecommendationStatus.APPLIED
EXPIRED, REJECTED = RecommendationStatus.EXPIRED, RecommendationStatus.REJECTED

OUTCOMES = "services.pricing.outcome_service"


def ran_out() -> datetime:
    return datetime.now(UTC) - timedelta(minutes=1)


def of(app, name: str):
    """A module of the application under test (the app fixture loads its own copies)."""
    return importlib.import_module(name)


async def outcomes(sessions) -> dict:
    async with sessions() as db:
        return {o.recommendation_id: o for o in (await db.execute(select(RecommendationOutcome))).scalars().all()}


async def status_of(sessions, recommendation_id) -> RecommendationStatus:
    async with sessions() as db:
        return (await db.get(PriceRecommendation, recommendation_id)).status


async def until_one_waits(sessions) -> None:
    """Returns once a connection of this test waits for a row that another one holds (PostgreSQL)."""
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity WHERE application_name = current_schema() AND wait_event_type = 'Lock'"
    )
    for _ in range(300):
        async with sessions() as db:
            if (await db.execute(waiting)).scalar_one():
                return
        await asyncio.sleep(0.1)
    raise AssertionError("no connection waits for another")


async def a_rejected_and_an_expired_one(app, sessions):
    """The shop, and the ids of a recommendation of its rule that was rejected and one that ran out."""
    shop = await a_shop(sessions)
    await shop.rule()
    rejected = await shop.recommendation(triggered_rule_id=shop.rule_id)
    async with sessions() as db:
        await app.approval.ApprovalService(db).reject(rejected, shop.user_id, "Too low for a serum")
    expired = await shop.recommendation(triggered_rule_id=shop.rule_id, valid_until=ran_out())
    assert await expire(app, sessions) == 1
    assert set(await outcomes(sessions)) == {rejected, expired}
    return shop, rejected, expired


async def test_each_that_runs_out_leaves_one(app, sessions, monkeypatch):
    monkeypatch.setattr(of(app, OUTCOMES), "_EXPIRED_BATCH", 2)
    shop, end = await a_shop(sessions), ran_out()
    await shop.rule()
    async with sessions() as db:
        (await db.get(Product, shop.product_id)).category = "Skin care"
        await db.commit()
    factors = {
        "scout_evidence": {"competitors": []},
        "analyst_evidence": {"competitor_count": 3, "confidence": {"data_quality": 0.7}},
        "strategist_evidence": {"recommended_price": "39.20"},
    }
    by_rule = await shop.recommendation(valid_until=end, triggered_rule_id=shop.rule_id, factors=factors)
    others = [await shop.recommendation(valid_until=end) for _ in range(4)]
    await shop.recommendation(REJECTED, valid_until=end)
    await shop.recommendation()
    await shop.recommendation(EXPIRED, valid_until=end - timedelta(days=3))  # from before there were any

    before = datetime.now(UTC)
    assert await expire(app, sessions) == 5

    stored = await outcomes(sessions)
    assert set(stored) == {by_rule, *others}
    assert {(o.merchant_decision, o.measurement_status) for o in stored.values()} == {
        ("expired", "measured_30d")  # the end of the measurement: no price was applied
    }
    # When it was written, as for every decision: the experiments' figures go by it (intelligence.py).
    assert min(o.decided_at for o in stored.values()) >= before
    outcome = stored[by_rule]
    assert (outcome.user_id, outcome.product_id, outcome.rule_id) == (shop.user_id, shop.product_id, shop.rule_id)
    assert (outcome.rule_type, outcome.product_category) == ("time_based", "Skin care")
    assert (outcome.competitor_count, outcome.confidence_data_quality) == (3, 0.7)
    assert (outcome.price_before, outcome.price_after) == (Decimal("40.00"), Decimal("39.20"))
    # The agents' evidence stays on the recommendation only.
    assert (outcome.scout_evidence, outcome.analyst_evidence, outcome.strategist_evidence) == (None, None, None)

    assert await expire(app, sessions) == 0
    assert len(await outcomes(sessions)) == 5


async def test_what_cannot_be_written_is_left_for_the_next_run(app, sessions, monkeypatch, caplog):
    service = of(app, OUTCOMES)
    monkeypatch.setattr(service, "_EXPIRED_BATCH", 1)
    shop = await a_shop(sessions)
    both = {await shop.recommendation(valid_until=ran_out()) for _ in range(2)}
    add_expired, failed = service.OutcomeService._add_expired, []

    async def fails_once(self, recommendation_ids):
        if not failed:
            failed.extend(recommendation_ids)
            await self.db.execute(text("SELECT secret FROM no_such_table"))
        await add_expired(self, recommendation_ids)

    monkeypatch.setattr(service.OutcomeService, "_add_expired", fails_once)
    with caplog.at_level(logging.ERROR):
        assert await expire(app, sessions) == 2

    assert {await status_of(sessions, recommendation_id) for recommendation_id in both} == {EXPIRED}
    assert set(await outcomes(sessions)) == both - set(failed)
    [line] = [r.getMessage() for r in caplog.records if "No outcome recorded" in r.getMessage()]
    assert line.startswith("No outcome recorded for 1 expired recommendations: ") and "secret" not in line

    assert await expire(app, sessions) == 0
    assert set(await outcomes(sessions)) == both


@pytest.mark.parametrize("answer", ["approve", "auto_approve_and_apply"])
async def test_so_does_one_that_is_approved_too_late(app, sessions, answer):
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation(valid_until=ran_out())

    async with sessions() as db:
        with pytest.raises(app.approval.ApprovalError) as refusal:
            await getattr(app.approval.ApprovalService(db), answer)(recommendation_id, shop.user_id)

    assert refusal.value.error_code == "RECOMMENDATION_EXPIRED"
    assert await status_of(sessions, recommendation_id) == EXPIRED
    assert await expire(app, sessions) == 0  # the job records it all the same
    [outcome] = (await outcomes(sessions)).values()
    assert (outcome.recommendation_id, outcome.merchant_decision) == (recommendation_id, "expired")


@pytest.mark.parametrize(("automatic", "recorded"), [(False, []), (True, ["expired"])])
async def test_one_the_merchant_approved_and_no_store_took_was_not_left_lying(
    app, sessions, stores, automatic, recorded
):
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation()
    stores.refuses["gid://shopify/Product/1"] = "FAILED"
    async with sessions() as db:
        with pytest.raises(app.approval.ApprovalError):
            await app.approval.ApprovalService(db).auto_approve_and_apply(
                recommendation_id, shop.user_id, automatic=automatic
            )
    assert await status_of(sessions, recommendation_id) == PENDING

    async with sessions() as db:
        (await db.get(PriceRecommendation, recommendation_id)).valid_until = ran_out()
        await db.commit()
    assert await expire(app, sessions) == 1

    assert await status_of(sessions, recommendation_id) == EXPIRED
    assert [o.merchant_decision for o in (await outcomes(sessions)).values()] == recorded


@pytest.mark.parametrize("by", ["the automation", "the merchant"])
async def test_who_applies_such_a_one_later_is_stored(app, sessions, stores, by):
    """The pricing screens and the daily limit go by reviewed_by and reviewed_at (_mark_applied)."""
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation()
    stores.refuses["gid://shopify/Product/1"] = "FAILED"
    async with sessions() as db:
        with pytest.raises(app.approval.ApprovalError):
            await app.approval.ApprovalService(db).auto_approve_and_apply(
                recommendation_id, shop.user_id, automatic=False
            )
    [approved] = await shop.recommendations()
    stores.refuses.clear()
    async with sessions() as db:
        await app.approval.ApprovalService(db).auto_approve_and_apply(
            recommendation_id, shop.user_id, automatic=by == "the automation"
        )

    [applied] = await shop.recommendations()
    assert applied.status == APPLIED
    if by == "the merchant":
        assert (applied.reviewed_by, applied.reviewed_at > approved.reviewed_at) == (shop.user_id, True)
    else:
        assert (applied.reviewed_by, applied.reviewed_at) == (None, None)


@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_a_rule_can_be_deleted_while_they_are_recorded(app, sessions, monkeypatch, caplog):
    """The outcome names the rule, and the deletion waits for the recommendations with the rule locked: each
    would have waited for the other."""
    shop = await a_shop(sessions)
    await shop.rule()
    recommendation_id = await shop.recommendation(valid_until=ran_out(), triggered_rule_id=shop.rule_id)
    service = of(app, OUTCOMES).OutcomeService
    add_expired, delete_rule = service._add_expired, of(app, "api.v1.routes.pricing.rules").delete_rule.__wrapped__

    async def after_the_rules_deletion(self, recommendation_ids):
        async with sessions() as db:
            await db.execute(text("SET LOCAL lock_timeout = '3s'"))
            await delete_rule(request=None, rule_id=shop.rule_id, db=db, current_user=SimpleNamespace(id=shop.user_id))
        await add_expired(self, recommendation_ids)

    monkeypatch.setattr(service, "_add_expired", after_the_rules_deletion)
    assert await expire(app, sessions) == 1

    assert "No outcome recorded" not in caplog.text
    [outcome] = (await outcomes(sessions)).values()
    assert (outcome.recommendation_id, outcome.rule_id) == (recommendation_id, None)


async def delete_product(app, db, shop) -> None:
    products = of(app, "services.products.product_service").ProductService(db)
    assert await products.delete(shop.product_id, shop.user_id)


async def erase_shop(app, db, _shop) -> None:
    erasure = of(app, "services.integration.shop_erasure").ShopErasureService(db)
    assert await erasure.erase_shop("test-store.myshopify.com")


@pytest.mark.parametrize("delete", [delete_product, erase_shop])
@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_a_product_deleted_while_its_outcome_is_recorded_goes_with_it(app, sessions, delete):
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation(EXPIRED, valid_until=ran_out())

    async with sessions() as db, sessions() as another:
        await of(app, OUTCOMES).OutcomeService(db)._add_expired([recommendation_id])
        deletion = asyncio.create_task(delete(app, another, shop))
        await until_one_waits(sessions)
        await db.commit()
        await deletion

    assert (await outcomes(sessions), await shop.recommendations()) == ({}, [])


@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_none_is_recorded_for_a_product_that_is_being_deleted(app, sessions, caplog):
    shop = await a_shop(sessions)
    await shop.recommendation(EXPIRED, valid_until=ran_out())

    async with sessions() as db, sessions() as another:
        await of(app, "services.products.cascade_delete").cascade_delete_product(another, shop.product_id)
        recording = asyncio.create_task(of(app, OUTCOMES).OutcomeService(db).record_expired())
        await until_one_waits(sessions)
        await another.commit()
        await recording

    assert "No outcome recorded" not in caplog.text
    assert (await outcomes(sessions), await shop.recommendations()) == ({}, [])


async def test_the_merchants_list_and_figures_leave_them_out(app, sessions):
    shop, rejected, _expired = await a_rejected_and_an_expired_one(app, sessions)
    route = of(app, "api.v1.routes.pricing.outcomes").list_outcomes

    async with sessions() as db:
        service = of(app, OUTCOMES).OutcomeService(db)
        assert (await service.get_accuracy_stats(shop.user_id))["total_outcomes"] == 1
        assert (await service.get_rule_performance(shop.rule_id, shop.user_id))["total_outcomes"] == 1
        assert [o.recommendation_id for o in await service.get_outcomes(shop.user_id)] == [rejected]
        page = await route(
            request=None,
            product_id=None,
            rule_id=None,
            outcome_label=None,
            days=30,
            pagination=PaginationParams(page=1, page_size=20),
            db=db,
            current_user=SimpleNamespace(id=shop.user_id),
        )
    assert (page.total, [item.recommendation_id for item in page.items]) == (1, [rejected])


async def test_the_merchants_pattern_counts_them_and_the_reasons_are_there(app, sessions):
    shop, _rejected, _expired = await a_rejected_and_an_expired_one(app, sessions)

    async with sessions() as db:
        service = of(app, "services.pricing.outcome_calibration").OutcomeCalibrationService(db)
        pattern = await service.get_merchant_modification_pattern(shop.user_id)
        elsewhere = await service.get_merchant_modification_pattern(shop.user_id, product_category="Garden")
        [rejection] = await service.get_merchant_rejection_reasons(shop.user_id)

    # The rates are of the answered ones, as before.
    assert (pattern["total_decisions"], pattern["rejection_rate"], pattern["expired_count"]) == (1, 100.0, 1)
    assert (elsewhere["total_decisions"], elsewhere["rejection_rate"], elsewhere["expired_count"]) == (0, None, 0)
    assert rejection["reason"] == "Too low for a serum"


async def test_the_learning_jobs_read_them_as_ignored_and_a_bounded_number(app, sessions, monkeypatch, caplog):
    _shop, rejected, expired = await a_rejected_and_an_expired_one(app, sessions)
    records = of(app, "services.scoring.learning.outcome_records")

    async with sessions() as db:
        rows = await records.fetch_decided_outcomes(db, 90)
        assert {row.recommendation_id: records.action_of(row) for row in rows} == {
            rejected: "rejected",
            expired: "ignored",
        }
        assert "read only the newest" not in caplog.text

        monkeypatch.setattr(records, "MAX_OUTCOMES", 1)
        [newest] = await records.fetch_decided_outcomes(db, 90)
    assert newest.recommendation_id == expired
    assert "read only the newest 1 outcomes of the last 90 days" in caplog.text


async def test_they_do_not_take_the_places_of_the_measured_ones(app, sessions, monkeypatch):
    shop, _rejected, _expired = await a_rejected_and_an_expired_one(app, sessions)
    applied = await shop.recommendation(APPLIED)
    records = of(app, "services.scoring.learning.outcome_records")
    monkeypatch.setattr(records, "MAX_OUTCOMES", 1)

    async with sessions() as db:
        outcome = await of(app, OUTCOMES).OutcomeService(db).record_merchant_decision(applied, shop.user_id, "accepted")
        outcome.created_at = datetime.now(UTC) - timedelta(days=8)
        await db.commit()
        assert await records.fetch_decided_outcomes(db, 90, measured_only=True) == []

        outcome.revenue_lift_7d = 2.5
        await db.commit()
        [measured] = await records.fetch_decided_outcomes(db, 90, measured_only=True)
    assert measured.recommendation_id == applied
