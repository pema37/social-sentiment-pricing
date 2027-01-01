"""
The minimum margin and the applies (BUG-520, 2026-12-29).

A recommendation can wait while the merchant enters a cost or a higher margin. No automatic apply takes
the price below the cost plus the margin as they are stored then, whatever was true when the
recommendation was made; it stays PENDING. The merchant's own approval is not refused.

What is recommended: tests/test_min_margin.py. The services, the database and the shop are those of
tests/test_r3b_guards_cooldown.py.
"""

# ruff: noqa: F811

from decimal import Decimal

import pytest

from models.price_recommendation import RecommendationStatus
from models.product import Product
from tests.test_r3b_guards_cooldown import (  # noqa: F401  fixtures and helpers
    AUTOMATIC_PATHS,
    Shop,
    _mock_core_config,
    _mock_core_logging,
    a_shop,
    app,
    apply_automatically,
    no_store_reads,
    price_events,
    refusals,
    refused_quietly,
    sessions,
    status_for,
    store,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]

PENDING, APPLIED = RecommendationStatus.PENDING, RecommendationStatus.APPLIED

BELOW_THE_MARGIN = "Minimum margin: this price is below the product's cost plus your minimum margin."


async def costs(shop: Shop, cost: str) -> None:
    """The merchant enters what the product costs them."""
    async with shop.sessions() as db:
        (await db.get(Product, shop.product_id)).cost = Decimal(cost)
        await db.commit()


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_no_automatic_path_goes_below_the_margin(app, sessions, store, refusals, path):
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation(status_for(path))  # 40.00 -> 39.20
    await costs(shop, "35.64")  # and 10 % is 39.21

    error = await apply_automatically(app, path, shop, recommendation_id)

    assert refused_quietly(path, error, BELOW_THE_MARGIN), error
    assert refusals == [BELOW_THE_MARGIN]
    assert store == []
    assert await shop.stored(recommendation_id) == (PENDING, None, Decimal("40.00"), 0)


@pytest.mark.parametrize(
    ("cost", "margin", "price", "applied"),
    [
        pytest.param("35.63", "10.00", "39.20", True, id="just at the margin"),
        pytest.param("35.63", "10.10", "39.20", False, id="the merchant raised the margin"),
        pytest.param("39.00", "0.00", "39.20", True, id="no margin asked for"),
        pytest.param("0.00", "10.00", "39.20", True, id="a cost of nothing"),
        pytest.param("40.00", "10.00", "41.00", True, id="too cheap already, raised part of the way"),
        pytest.param("40.00", "10.00", "39.99", False, id="too cheap already, lowered"),
    ],
)
async def test_the_cost_and_the_margin_stored_now_count(app, sessions, store, refusals, cost, margin, price, applied):
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation(recommended_price=Decimal(price))
    await costs(shop, cost)
    await shop.settings(min_margin_percent=Decimal(margin))

    await apply_automatically(app, "auto_approve_and_apply", shop, recommendation_id)

    assert refusals == [None if applied else BELOW_THE_MARGIN]
    assert store == ([Decimal(price)] if applied else [])


async def test_the_merchants_own_approval_is_not_refused(app, sessions, store, refusals):
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation()  # 40.00 -> 39.20
    await costs(shop, "39.00")

    async with sessions() as db:
        await app.approval.ApprovalService(db).auto_approve_and_apply(recommendation_id, shop.user_id, automatic=False)

    assert refusals == []
    assert await shop.stored(recommendation_id) == (APPLIED, None, Decimal("39.20"), 1)
