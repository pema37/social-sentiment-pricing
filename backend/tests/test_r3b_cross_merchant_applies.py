"""
The merchant's own Approve and Apply, through their routes (step cross, 2026-12-23).

What holds an automatic apply back does not hold them back: the daily limit, the global cooldown,
the auto-approval settings, Auto-Pricing, the volatility and manual-review checks, a price changed
since, another recommendation of the product being applied. Each obstacle is first shown to stop
an automatic apply of the same recommendation.

The guards of every apply still stop them: the minimum and maximum price, the product's and the
rule's, and the claim of another apply on the recommendation.

The application, the database, the store and the seed are those of tests/test_r2b_apply_routes.py.
They are imported from there, so the tests' parameters of the same names are no redefinition.
"""

# ruff: noqa: F811

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlmodel import select

from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule
from models.pricing_settings import PricingSettings
from models.product import Product
from tests.test_r2b_apply_routes import (  # noqa: F401  fixtures and helpers
    _mock_core_config,
    _mock_core_logging,
    api,
    app,
    seed,
    session_factory,
    store,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]

PENDING, APPLIED = RecommendationStatus.PENDING, RecommendationStatus.APPLIED
APPROVED, AUTO_APPROVED = RecommendationStatus.APPROVED, RecommendationStatus.AUTO_APPROVED

# Each button, and the status of the recommendation it is pressed on.
BUTTONS = {"approve": PENDING, "apply": APPROVED}

CLAIM_RECOVERED_NOTE = "The last apply did not finish. Review and approve it again."

# What an automatic apply is refused for, and the code of its refusal.
OBSTACLES = {
    "the daily limit": "DAILY_LIMIT_REACHED",
    "a price change inside the global cooldown": "REQUIRES_REVIEW",
    "a rejection inside the global cooldown": "REQUIRES_REVIEW",
    "the blackout hours": "REQUIRES_REVIEW",
    "a confidence below the merchant's threshold": "REQUIRES_REVIEW",
    "a decrease past the merchant's limit": "REQUIRES_REVIEW",
    "auto-approval switched off": "REQUIRES_REVIEW",
    "Auto-Pricing switched off for the product": "REQUIRES_REVIEW",
    "a volatile price": "REQUIRES_REVIEW",
    "the manual-review flag of the rule's max change": "REQUIRES_REVIEW",
    "a price changed since the recommendation": "REQUIRES_REVIEW",
    "another recommendation of the product being applied": "REQUIRES_REVIEW",
    "an earlier apply that did not finish": "REQUIRES_REVIEW",
}


async def put_in_the_way(obstacle: str, session_factory, seeded) -> None:
    now = datetime.now(UTC)

    def another_recommendation(status, **values) -> PriceRecommendation:
        return PriceRecommendation(
            user_id=seeded.user_id,
            product_id=seeded.product_id,
            current_price=Decimal("40.00"),
            recommended_price=Decimal("39.60"),
            change_percent=Decimal("-1.00"),
            confidence_score=Decimal("0.90"),
            reasoning="Competitors lowered their prices.",
            status=status,
            valid_until=now + timedelta(days=1),
            created_at=now,
            **values,
        )

    def price_change(new_price: str, reason: ChangeReason, ago: timedelta) -> PriceHistory:
        return PriceHistory(
            user_id=seeded.user_id,
            product_id=seeded.product_id,
            old_price=Decimal("41.00"),
            new_price=Decimal(new_price),
            change_percent=Decimal("0.00"),
            change_reason=reason.value,
            created_at=now - ago,
        )

    async with session_factory() as db:
        settings = (await db.execute(select(PricingSettings))).scalars().one()
        product = await db.get(Product, seeded.product_id)
        recommendation = await db.get(PriceRecommendation, seeded.rec_id)
        match obstacle:
            case "the daily limit":
                settings.max_auto_changes_per_day = 1
                # An hour from now: still today's when the test runs across midnight UTC.
                db.add(another_recommendation(APPLIED, applied_at=now + timedelta(hours=1)))
            case "a price change inside the global cooldown":
                db.add(price_change("40.00", ChangeReason.RECOMMENDATION_APPLIED, timedelta(hours=1)))
            case "a rejection inside the global cooldown":
                rejected = {"reviewed_at": now - timedelta(hours=1), "reviewed_by": seeded.user_id}
                db.add(another_recommendation(RecommendationStatus.REJECTED, **rejected))
            case "the blackout hours":
                settings.blackout_hours_start, settings.blackout_hours_end = 0, 24
            case "a confidence below the merchant's threshold":
                settings.auto_approve_min_confidence = Decimal("0.95")
            case "a decrease past the merchant's limit":
                settings.auto_approve_max_decrease = Decimal("1.00")
            case "auto-approval switched off":
                settings.auto_approve_enabled = False
            case "Auto-Pricing switched off for the product":
                product.auto_pricing_enabled = False
            case "a volatile price":
                for days, price in enumerate(("25.00", "55.00", "30.00", "40.00"), start=2):
                    db.add(price_change(price, ChangeReason.SYNC, timedelta(days=days)))
            case "the manual-review flag of the rule's max change":
                recommendation.factors = {"manual_review_required": {"source": "max_change_exceeded"}}
            case "a price changed since the recommendation":
                product.current_price = Decimal("41.00")
            case "another recommendation of the product being applied":
                db.add(another_recommendation(AUTO_APPROVED, applied_at=now))
            case "an earlier apply that did not finish":
                recommendation.rejection_reason = CLAIM_RECOVERED_NOTE
            case _:
                raise AssertionError(obstacle)
        await db.commit()


async def set_recommendation(session_factory, seeded, **values) -> None:
    async with session_factory() as db:
        recommendation = await db.get(PriceRecommendation, seeded.rec_id)
        for name, value in values.items():
            setattr(recommendation, name, value)
        await db.commit()


async def stored(session_factory, seeded) -> PriceRecommendation:
    async with session_factory() as db:
        return await db.get(PriceRecommendation, seeded.rec_id)


async def press(button: str, api, seeded):
    api.user_id = seeded.user_id
    return await api.client.post(f"/api/v1/pricing/recommendations/{seeded.rec_id}/{button}")


@pytest.mark.parametrize("button", BUTTONS)
@pytest.mark.parametrize("obstacle", OBSTACLES)
async def test_the_merchant_applies_what_no_automatic_apply_may(app, api, session_factory, store, obstacle, button):
    seeded = await seed(session_factory, automatic=True)
    await put_in_the_way(obstacle, session_factory, seeded)
    async with session_factory() as db:
        with pytest.raises(app.ApprovalError) as refused:
            await app.ApprovalService(db).auto_approve_and_apply(seeded.rec_id, seeded.user_id)
    assert (refused.value.error_code, store.pushed) == (OBSTACLES[obstacle], [])
    await set_recommendation(session_factory, seeded, status=BUTTONS[button])

    answer = await press(button, api, seeded)

    assert (answer.status_code, answer.json()["status"]) == (200, "applied"), answer.text
    assert store.pushed == [seeded.product_id]
    recommendation = await stored(session_factory, seeded)
    assert (recommendation.status, recommendation.reviewed_by) == (APPLIED, seeded.user_id)


async def test_without_an_obstacle_the_automatic_apply_goes_through(app, session_factory, store):
    """So it is the obstacle that stops it above."""
    seeded = await seed(session_factory, automatic=True)

    async with session_factory() as db:
        await app.ApprovalService(db).auto_approve_and_apply(seeded.rec_id, seeded.user_id)

    assert store.pushed == [seeded.product_id]


@pytest.mark.parametrize("button", BUTTONS)
@pytest.mark.parametrize("whose", [Product, PricingRule], ids=["the product's", "the rule's"])
@pytest.mark.parametrize(("bound", "price"), [("min_price", "39.50"), ("max_price", "39.00")])
async def test_the_merchant_is_refused_past_the_price_bounds(api, session_factory, store, bound, price, whose, button):
    """The recommended price is 39.20."""
    seeded = await seed(session_factory)
    async with session_factory() as db:
        rule = (await db.execute(select(PricingRule))).scalars().one()
        setattr((await db.execute(select(whose))).scalars().one(), bound, Decimal(price))
        await db.commit()
    await set_recommendation(session_factory, seeded, status=BUTTONS[button], triggered_rule_id=rule.id)

    answer = await press(button, api, seeded)

    assert (answer.status_code, answer.json()["detail"]["error_code"]) == (422, "OUT_OF_BOUNDS"), answer.text
    assert store.pushed == []
    recommendation = await stored(session_factory, seeded)
    assert (recommendation.status, recommendation.applied_at) == (BUTTONS[button], None)


@pytest.mark.parametrize("button", BUTTONS)
@pytest.mark.parametrize("status", [AUTO_APPROVED, APPROVED], ids=["an automatic apply", "the merchant's"])
async def test_the_merchant_is_refused_while_another_apply_holds_the_recommendation(
    api, session_factory, store, status, button
):
    seeded = await seed(session_factory)
    claimed_at = datetime.now(UTC)
    await set_recommendation(session_factory, seeded, status=status, applied_at=claimed_at)

    answer = await press(button, api, seeded)

    assert (answer.status_code, answer.json()["detail"]["error_code"]) == (409, "APPLY_IN_PROGRESS"), answer.text
    assert store.pushed == []
    recommendation = await stored(session_factory, seeded)
    assert (recommendation.status, recommendation.applied_at) == (status, claimed_at)
