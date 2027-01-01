"""
The diagnosis of a product (GET ./recommendations/diagnose/{product_id}) stores nothing, and names what holds a
recommendation back (BUG-1039, 2026-12-31).

It stored the recommendation it made, as a pending one. With automatic approval on, the next hourly run applied it:
a look at the diagnosis changed a price within the hour. And a second look said that nothing could be recommended,
because the first one's recommendation was pending and its rule in its cooldown.

The real routes and services, on the database of tests/test_r3b_gen_a_pricing_routes.py.
"""

from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete

from models.price_recommendation import PriceRecommendation
from models.pricing_rule import RuleType
from models.pricing_settings import PricingSettings
from tests.test_r3b_gen_a_pricing_routes import (  # noqa: F401  fixtures and helpers
    TABLES,
    _mock_core_config,
    _mock_core_logging,
    a_competitor,
    a_listing,
    a_merchant,
    a_product,
    a_rule,
    a_store_link,
    api,
    app,
    ask,
    diagnose,
    no_store_reads,
    save,
    session_factory,
    store,
    stored,
)

pytestmark = pytest.mark.timeout(300)


async def every_row(session_factory) -> dict[str, list[str]]:  # noqa: F811
    async with session_factory() as db:
        return {table.name: [str(row) for row in (await db.execute(table.select())).all()] for table in TABLES}


def named(body: dict, code: str) -> list[str]:
    return [issue for issue in body["issues"] if issue.startswith(f"{code}: ")]


@pytest.mark.parametrize("by_rule", [True, False], ids=["a rule's price", "a competitor's price"])
async def test_the_diagnosis_shows_what_a_generation_gives_and_stores_nothing(
    api,  # noqa: F811
    session_factory,  # noqa: F811
    store,  # noqa: F811
    by_rule,
):
    """For a product whose recommendations are applied automatically, of a merchant without stored settings."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id, auto_pricing_enabled=True)
    await a_store_link(session_factory, api.user_id, product_id)
    if by_rule:
        await a_rule(session_factory, api.user_id, product_id=product_id)
    else:
        await a_competitor(session_factory, api.user_id, product_id, current_price=Decimal("30.00"))
    async with session_factory() as db:
        await db.execute(delete(PricingSettings))
        await db.commit()
    before = await every_row(session_factory)

    first, second = await diagnose(api, product_id), await diagnose(api, product_id)

    assert await every_row(session_factory) == before
    assert (second, store.pushed) == (first, [])
    (preview,) = first["recommendations"]
    assert (preview["id"], preview["status"], first["summary"]["can_generate"]) == (None, "preview", True)
    assert preview["recommended_price"] == ("42.00" if by_rule else "29.40")
    generated = await ask(api, "POST", f"/recommendations/generate/{product_id}")
    for value in ("current_price", "recommended_price", "change_percent"):
        assert Decimal(generated[value]) == Decimal(preview[value]), value


async def test_the_diagnosis_goes_by_the_stores_price_and_leaves_the_stored_one(app, api, session_factory):  # noqa: F811
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    await a_rule(session_factory, api.user_id, product_id=product_id)
    before = await every_row(session_factory)

    with patch.object(app.price_sync.PriceSyncService, "get_live_price", AsyncMock(return_value=Decimal("50.00"))):
        body = await diagnose(api, product_id)

    (preview,) = body["recommendations"]
    assert body["product"]["current_price"] == "40.00"
    assert (preview["current_price"], preview["recommended_price"]) == ("50.00", "52.50")
    assert named(body, "STORE_PRICE_DIFFERS") == [
        "STORE_PRICE_DIFFERS: Your store shows 50.00 and ActualPrice 40.00. The next run takes over the store's "
        "price, and this diagnosis goes by it"
    ]
    assert await every_row(session_factory) == before


async def test_a_pending_recommendation_is_named_beside_the_preview(api, session_factory):  # noqa: F811
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    await a_competitor(session_factory, api.user_id, product_id, current_price=Decimal("30.00"))
    await ask(api, "POST", f"/recommendations/generate/{product_id}")
    (waiting,) = await stored(session_factory, PriceRecommendation)

    body = await diagnose(api, product_id)

    assert named(body, "PENDING_RECOMMENDATION") == [
        f"PENDING_RECOMMENDATION: The recommendation of 29.40 from {waiting.created_at.isoformat()} ({waiting.id}) "
        f"waits for a decision until {waiting.valid_until.isoformat()}. No other one is made until then"
    ]
    assert [found["recommended_price"] for found in body["recommendations"]] == ["29.40"]
    assert (body["summary"]["can_generate"], named(body, "NO_RECOMMENDATION_GENERATED")) == (False, [])


@pytest.mark.parametrize("is_active", [True, False])
async def test_a_product_that_is_switched_off_is_named(api, session_factory, is_active):  # noqa: F811
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id, is_active=is_active)

    body = await diagnose(api, product_id)

    said = ["PRODUCT_NOT_ACTIVE: This product is switched off, so no run looks at it"]
    assert named(body, "PRODUCT_NOT_ACTIVE") == ([] if is_active else said)


NOTHING = "No active rule gives a price now, and "
WHY_NOTHING = {
    "no price": ({"current_price": Decimal("0")}, True, "30.00", "The product has no price to change"),
    "at its goal": (
        {"max_price": Decimal("40.00")},
        True,
        None,
        "Rule 'Raise it' matches, and within the price limits it gives the price the product has already",
    ),
    "nothing to go by": ({}, False, None, NOTHING + "there is no competitor price to go by"),
    "near": (
        {},
        False,
        "38.00",
        NOTHING + "the competitor's price of 38.00 is near yours: without a rule, a price is changed when it is more "
        "than 10 % above or 15 % below it",
    ),
    "the limits": (
        {"min_price": Decimal("40.00")},
        False,
        "30.00",
        NOTHING + "the price limits leave no change of 1 % or more towards the competitor's price of 30.00",
    ),
}


@pytest.mark.parametrize("case", WHY_NOTHING)
async def test_the_diagnosis_says_why_nothing_is_recommended(api, session_factory, case):  # noqa: F811
    fields, with_rule, competitor_price, why = WHY_NOTHING[case]
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id, **fields)
    if with_rule:
        await a_rule(session_factory, api.user_id, product_id=product_id)
    if competitor_price:
        await a_competitor(session_factory, api.user_id, product_id, current_price=Decimal(competitor_price))

    body = await diagnose(api, product_id)

    assert (body["recommendations"], body["summary"]["can_generate"]) == ([], False)
    assert named(body, "NO_RECOMMENDATION_GENERATED") == [f"NO_RECOMMENDATION_GENERATED: {why}"]


async def test_a_viral_rule_that_asks_for_a_reach_is_named(api, session_factory):  # noqa: F811
    """It never acts (BUG-735), and looked like one whose time has not come."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    viral = {"product_id": product_id, "rule_type": RuleType.VIRAL_DETECTION}
    await a_rule(session_factory, api.user_id, "Old", viral_threshold_reach=5000, **viral)
    await a_rule(session_factory, api.user_id, "New", viral_threshold_engagement=300, **viral)
    await a_rule(session_factory, api.user_id, "Off", viral_threshold_reach=5000, is_active=False, **viral)

    body = await diagnose(api, product_id)

    assert named(body, "RULE_WAITS_FOR_REACH") == [
        "RULE_WAITS_FOR_REACH: Rule 'Old' asks for a reach, which Reddit does not tell, so it never acts. Give it a "
        "number of votes and comments instead"
    ]
    assert (body["signals"]["viral_engagement"], body["signals"]["viral_sentiment"]) == (0, None)


async def test_a_sold_out_page_is_named_when_another_page_counts_instead(api, session_factory):  # noqa: F811
    """The merchant sees 30.00 on the competitor page and wonders why it is not used."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    rival = await a_competitor(
        session_factory, api.user_id, product_id, current_price=Decimal("30.00"), price_available=False
    )

    alone = await diagnose(api, product_id)
    await save(session_factory, a_listing(product_id, rival, "Big rival"))
    beside = await diagnose(api, product_id)

    assert (alone["signals"]["competitor_prices"], named(alone, "COMPETITOR_PAGE_SOLD_OUT")) == ({str(rival): 30.0}, [])
    assert beside["signals"]["competitor_prices"] == {str(rival): 38.0}
    assert named(beside, "COMPETITOR_PAGE_SOLD_OUT") == [
        "COMPETITOR_PAGE_SOLD_OUT: 'Rival serum' was not available at 'Rival' when its page was last read. Its price is "
        "not used while another page of this competitor offers the product"
    ]
