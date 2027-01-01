"""
A limit for the total change of a price over time (BUG-923, 2026-12-29).

Every limit on an automatic change held for that one change, so small changes added up. Of daily cuts
of 8 % the 8th was the first one refused, with the price down 44 %; of 3 % none was, and the price was
down 70 % after 39 days.

An automatic apply is now refused when it would take the price more than 20 % above or below the
price the product had 30 days ago (services/pricing/total_change.py). The newest price since then that
the merchant set or approved, or that the store sent, is a new start. A change back towards that price
is not refused, and the merchant's own Approve is not limited. A recommendation past the limit says so
when it is made: factors["manual_review_required"].

The services, the database and the shop are those of tests/test_r3b_guards_cooldown.py.
"""

# ruff: noqa: F811

import importlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlmodel import select

from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import RecommendationStatus
from models.product import Product
from models.user import User
from tests.test_r3b_guards_cooldown import (  # noqa: F401  fixtures and helpers
    AUTOMATIC_PATHS,
    GENERATION_PATHS,
    Shop,
    _mock_core_config,
    _mock_core_logging,
    a_shop,
    app,
    apply_automatically,
    generate,
    no_store_reads,
    price_events,
    ready_to_recommend,
    refusals,
    refused_quietly,
    sessions,
    status_for,
    store,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]

PENDING, APPLIED = RecommendationStatus.PENDING, RecommendationStatus.APPLIED

LIMIT = (
    "Total change: this takes the price more than 20% away from the price of 30 days ago, "
    "or from the last one since then that you set or your store sent."
)

# Who made an earlier change of the price: a recommendation applied without the merchant, or by them,
# or the change reason of any other row of the price history.
AUTOMATION, APPROVAL = "an automatic apply", "the merchant's approval"

# Nothing but the limit on the total change stops an automatic apply.
ANY_CHANGE = {
    "global_cooldown_hours": 0,
    "auto_approve_min_confidence": Decimal("0.10"),
    "auto_approve_max_increase": Decimal("100.00"),
    "auto_approve_max_decrease": Decimal("100.00"),
}


async def changed(shop: Shop, old: str, new: str, days_ago: float, by: str, *, product_id: UUID | None = None) -> None:
    """A change of the product's price `days_ago`, as its writer records it."""
    then = datetime.now(UTC) - timedelta(days=days_ago)
    product_id = product_id or shop.product_id
    recommendation_id = None
    if by in (AUTOMATION, APPROVAL):
        recommendation_id = await shop.recommendation(
            APPLIED,
            product_id=product_id,
            current_price=Decimal(old),
            recommended_price=Decimal(new),
            reviewed_by=shop.user_id if by == APPROVAL else None,
            applied_at=then,
            created_at=then,
        )
    await shop.add(
        PriceHistory(
            user_id=shop.user_id,
            product_id=product_id,
            old_price=Decimal(old),
            new_price=Decimal(new),
            change_percent=Decimal("0.00"),
            change_reason=ChangeReason.RECOMMENDATION_APPLIED.value if recommendation_id else by,
            recommendation_id=recommendation_id,
            created_at=then,
        )
    )


async def recommend_and_apply(app, shop: Shop, price: str, path: str = "auto_approve_and_apply"):
    """An automatic apply of a recommendation of `price`: the ApprovalError, or None once applied."""
    async with shop.sessions() as db:
        current = (await db.get(Product, shop.product_id)).current_price
    recommendation_id = await shop.recommendation(
        status_for(path), current_price=current, recommended_price=Decimal(price)
    )
    return await apply_automatically(app, path, shop, recommendation_id)


def refused(error) -> bool:
    return error is not None and (error.error_code, error.message) == ("REQUIRES_REVIEW", LIMIT)


# ---------------------------------------------------------------------------
# The numbers of BUG-923
# ---------------------------------------------------------------------------


async def a_day_passes(shop: Shop) -> None:
    async with shop.sessions() as db:
        for change in (await db.execute(select(PriceHistory))).scalars().all():
            change.created_at -= timedelta(days=1)
        await db.commit()


@pytest.mark.parametrize(
    ("percent", "prices", "next_price"),
    [
        pytest.param(8, ["92.00", "84.64"], "77.87", id="8 % a day"),
        pytest.param(5, ["95.00", "90.25", "85.74", "81.45"], "77.38", id="5 % a day"),
        pytest.param(3, ["97.00", "94.09", "91.27", "88.53", "85.87", "83.29", "80.79"], "78.37", id="3 % a day"),
    ],
)
async def test_daily_cuts_end_at_20_percent_in_total(app, sessions, store, refusals, percent, prices, next_price):
    shop = await a_shop(sessions, **ANY_CHANGE)
    async with sessions() as db:
        (await db.get(Product, shop.product_id)).current_price = Decimal("100.00")
        await db.commit()

    async def a_cut() -> None:
        """The hourly batch on a recommendation of `percent` less, unless one waits already."""
        async with sessions() as db:
            price = (await db.get(Product, shop.product_id)).current_price
        if not any(recommendation.status == PENDING for recommendation in await shop.recommendations()):
            cut = (price * (100 - percent) / 100).quantize(Decimal("0.01"))
            await shop.recommendation(current_price=price, recommended_price=cut, change_percent=Decimal(-percent))
        async with sessions() as db:
            await app.approval.ApprovalService(db).process_auto_approvals(shop.user_id)
        await a_day_passes(shop)

    for _day in range(30):
        await a_cut()

    assert [str(price) for price in store] == prices
    assert set(refusals[-(30 - len(prices)) :]) == {LIMIT}

    # The first cut is 30 days old now: the limit counts from the price after it.
    await a_cut()
    assert [str(price) for price in store] == [*prices, next_price]


# ---------------------------------------------------------------------------
# The price the change is counted from
# ---------------------------------------------------------------------------

SYNC = ChangeReason.SYNC.value

# The changes on record (old price, new price, days ago, by whom), the last one to today's 40.00, and
# the lowest price an automatic apply may set after them.
COUNTED_FROM = [
    pytest.param([], "32.00", id="no change on record: today's price"),
    pytest.param(
        [("48.00", "44.00", 25, AUTOMATION), ("44.00", "40.00", 5, AUTOMATION)],
        "38.40",
        id="automatic changes only: the price before the first of them",
    ),
    pytest.param(
        [("60.00", "48.00", 31, AUTOMATION), ("48.00", "44.00", 25, AUTOMATION), ("44.00", "40.00", 5, AUTOMATION)],
        "38.40",
        id="not what is older than 30 days",
    ),
    *(
        pytest.param(
            [("60.00", "45.00", 20, AUTOMATION), ("45.00", "42.00", 10, by), ("42.00", "40.00", 5, AUTOMATION)],
            "33.60",
            id=f"a new start: {name}",
        )
        for name, by in {
            "the merchant's approval": APPROVAL,
            "the merchant's own price": ChangeReason.MANUAL.value,
            "the store's price": ChangeReason.SYNC.value,
            "the merchant's import": ChangeReason.IMPORT.value,
        }.items()
    ),
    pytest.param(
        [
            ("70.00", "60.00", 20, ChangeReason.MANUAL.value),
            ("60.00", "42.00", 10, ChangeReason.SYNC.value),
            ("42.00", "40.00", 5, AUTOMATION),
        ],
        "33.60",
        id="the newest of two starts",
    ),
    pytest.param(
        [
            ("60.00", "45.00", 20, AUTOMATION),
            ("45.00", "45.90", 10, ChangeReason.SYNC.value),
            ("45.90", "40.00", 5, AUTOMATION),
        ],
        "36.72",
        id="a new start: a small change in the store that is no rounding",
    ),
    *(
        pytest.param(
            [("48.00", "44.00", 20, AUTOMATION), ("44.00", ours, 5, AUTOMATION), (ours, "40.00", 4, SYNC)],
            "38.40",
            id=f"no new start: the store made 40 of {ours}",
        )
        for ours in ("40.40", "40.90", "39.20")
    ),
    *(
        pytest.param(
            [("48.00", "44.00", 20, AUTOMATION), ("44.00", "40.00", 5, reason.value)],
            "38.40",
            id=f"no new start: {reason.value}",
        )
        for reason in (ChangeReason.COMPETITOR_RESPONSE, ChangeReason.SCHEDULED, ChangeReason.ROLLBACK)
    ),
    pytest.param(
        # The history row of an applied recommendation, without the recommendation.
        [("48.00", "40.00", 5, ChangeReason.RECOMMENDATION_APPLIED.value)],
        "38.40",
        id="no new start: an applied recommendation nobody knows the reviewer of",
    ),
]


@pytest.mark.parametrize(("changes", "lowest"), COUNTED_FROM)
async def test_what_the_total_change_is_counted_from(app, sessions, store, changes, lowest):
    shop = await a_shop(sessions, **ANY_CHANGE)
    for change in changes:
        await changed(shop, *change)

    assert refused(await recommend_and_apply(app, shop, str(Decimal(lowest) - Decimal("0.01"))))
    assert store == []

    assert await recommend_and_apply(app, shop, lowest) is None
    assert store == [Decimal(lowest)]


async def test_other_products_and_other_accounts_do_not_count(app, sessions, store):
    shop = await a_shop(sessions, **ANY_CHANGE)
    now = datetime.now(UTC)
    other_user = User(id=uuid4(), email="other@example.com", username="other", hashed_password="x", is_active=True)
    other_product = Product(
        id=uuid4(),
        user_id=shop.user_id,
        name="Cleanser",
        sku="SKU-other",
        current_price=Decimal("40.00"),
        created_at=now,
        updated_at=now,
    )
    await shop.add(other_user, other_product)
    await changed(shop, "80.00", "40.00", 5, AUTOMATION, product_id=other_product.id)
    await changed(Shop(sessions, other_user.id, shop.product_id), "80.00", "40.00", 5, AUTOMATION)

    assert await recommend_and_apply(app, shop, "32.00") is None

    assert store == [Decimal("32.00")]


# ---------------------------------------------------------------------------
# Up as well as down, and back
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "price", "applied"),
    [
        pytest.param("36.00", "43.20", True, id="up to 20 % above"),
        pytest.param("36.00", "43.21", False, id="past 20 % above"),
        # +20.004 %, which is 20.00 % to the merchant's own limits and on every screen.
        pytest.param("49.99", "59.99", True, id="20.00 % above, rounded as the other limits are"),
        # The price is past the limit already (changes of before the limit, an earlier window).
        pytest.param("60.00", "44.00", True, id="from far below, up"),
        pytest.param("60.00", "39.90", False, id="from far below, further down"),
        pytest.param("60.00", "72.00", True, id="from far below to 20 % above"),
        pytest.param("60.00", "72.01", False, id="from far below past 20 % above"),
        pytest.param("30.00", "37.00", True, id="from far above, down"),
        pytest.param("30.00", "40.10", False, id="from far above, further up"),
        pytest.param("30.00", "23.99", False, id="from far above past 20 % below"),
    ],
)
async def test_only_a_change_further_away_is_refused(app, sessions, store, before, price, applied):
    """`before`: the price five days ago, which an automatic apply changed to today's 40.00."""
    shop = await a_shop(sessions, **ANY_CHANGE)
    await changed(shop, before, "40.00", 5, AUTOMATION)

    error = await recommend_and_apply(app, shop, price)

    assert (error is None, refused(error)) == (applied, not applied)
    assert store == ([Decimal(price)] if applied else [])


# ---------------------------------------------------------------------------
# Every automatic path, and the merchant
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_every_automatic_path_leaves_it_to_the_merchant(app, sessions, store, refusals, path):
    shop = await a_shop(sessions, **ANY_CHANGE)
    await changed(shop, "50.00", "40.00", 5, AUTOMATION)
    recommendation_id = await shop.recommendation(status_for(path))  # 40.00 -> 39.20

    error = await apply_automatically(app, path, shop, recommendation_id)

    assert refused_quietly(path, error, LIMIT), error
    assert refusals == [LIMIT]
    assert store == []
    assert await shop.stored(recommendation_id) == (PENDING, None, Decimal("40.00"), 1)


async def test_the_merchants_approval_is_not_limited_and_is_a_new_start(app, sessions, store, refusals):
    shop = await a_shop(sessions, **ANY_CHANGE)
    await changed(shop, "50.00", "40.00", 5, AUTOMATION)
    recommendation_id = await shop.recommendation()  # 40.00 -> 39.20

    async with sessions() as db:
        await app.approval.ApprovalService(db).auto_approve_and_apply(recommendation_id, shop.user_id, automatic=False)

    assert refusals == []
    assert await shop.stored(recommendation_id) == (APPLIED, None, Decimal("39.20"), 2)
    assert refused(await recommend_and_apply(app, shop, "31.35"))
    assert await recommend_and_apply(app, shop, "31.36") is None  # 20 % below 39.20
    assert store == [Decimal("39.20"), Decimal("31.36")]


# ---------------------------------------------------------------------------
# What the review queue is told
# ---------------------------------------------------------------------------


def past_the_limit(change: float, reference: float) -> dict:
    return {
        "source": "total_change_exceeded",
        "change_percent": change,
        "max_change_percent": 20.0,
        "reference_price": reference,
        "days": 30,
    }


# What each generation path recommends at 40.00 (the rule 39.20, the fallback 42.00), and a price five
# days ago that puts it past the limit, or not.
RECOMMENDED = [
    pytest.param("rule", "50.00", past_the_limit(-21.6, 50.0), id="rule, past the limit"),
    pytest.param("competitor fallback", "34.00", past_the_limit(23.53, 34.0), id="fallback, past the limit"),
    pytest.param("rule", "44.00", None, id="rule, within it"),
    pytest.param("competitor fallback", "38.00", None, id="fallback, within it"),
]


@pytest.mark.parametrize(("path", "before", "reason"), RECOMMENDED)
async def test_a_recommendation_past_the_limit_says_so_and_waits(app, sessions, store, path, before, reason):
    shop = await a_shop(sessions, **ANY_CHANGE)
    await changed(shop, before, "40.00", 5, AUTOMATION)
    await ready_to_recommend(shop, path)

    created = await generate(app, shop)

    assert created.factors.get("manual_review_required") == reason
    assert created.requires_approval is (reason is not None)
    assert created.status == (PENDING if reason else APPLIED)
    assert store == ([] if reason else [created.recommended_price])


@pytest.mark.parametrize("path", GENERATION_PATHS)
async def test_the_reason_is_added_to_that_of_a_volatile_price(app, sessions, store, path):
    shop = await a_shop(sessions, **ANY_CHANGE)
    start = "50.00" if path == "rule" else "34.00"
    for change in ((start, "60.00", 6), ("60.00", "30.00", 4), ("30.00", "40.00", 2)):
        await changed(shop, *change, AUTOMATION)
    await ready_to_recommend(shop, path)

    created = await generate(app, shop)

    flag = created.factors["manual_review_required"]
    assert flag["source"] in ("market_volatility", "price_volatility")
    assert [reason["source"] for reason in flag["also"]] == ["total_change_exceeded"]
    assert created.requires_approval is True
    assert store == []


async def test_a_failed_read_costs_the_flag_not_the_recommendation(app, sessions, store, monkeypatch, caplog):
    """The automatic apply reads again, and applies nothing when it cannot."""
    shop = await a_shop(sessions, **ANY_CHANGE)
    await changed(shop, "50.00", "40.00", 5, AUTOMATION)
    await ready_to_recommend(shop, "rule")
    total_change = importlib.import_module("services.pricing.total_change")  # the one the services use
    monkeypatch.setattr(total_change, "reference_price", AsyncMock(side_effect=OSError("db-7.internal refused")))

    created = await generate(app, shop)

    assert (created.recommended_price, created.status) == (Decimal("39.20"), PENDING)
    assert "manual_review_required" not in created.factors
    assert store == []
    assert f"Total change of product {shop.product_id} not read (OSError): not flagged" in caplog.text
    assert "db-7.internal" not in caplog.text


async def test_the_flag_is_what_the_automatic_checks_refuse(app, sessions, store, refusals):
    shop = await a_shop(sessions, **ANY_CHANGE)
    await changed(shop, "50.00", "40.00", 5, AUTOMATION)
    await ready_to_recommend(shop, "rule")
    await generate(app, shop)

    async with sessions() as db:
        assert await app.approval.ApprovalService(db).process_auto_approvals(shop.user_id) == []

    assert refusals == [app.approval.MANUAL_REVIEW_REFUSAL]
