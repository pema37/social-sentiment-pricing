"""
The minimum margin (BUG-520, 2026-12-29).

PricingSettings.min_margin_percent was stored and read by nothing: a rule or a competitor's price could
recommend a price below what the product costs the merchant. Where a product has a cost, no
recommendation goes below the cost plus the margin now (margin_floor in
services/pricing/recommendation_helpers.py), for the rules, a competitor's price alone, the rule test
and the simulation alike. A product that is cheaper than that already may be raised, also part of the
way, but not lowered. When the maximum price is below it there is no recommendation, and the test, the
simulation and the diagnosis say why.

The routes, the services and the database are those of tests/test_r3b_gen_a_pricing_routes.py. The
automatic applies: tests/test_min_margin_apply.py.
"""

# ruff: noqa: F811

import importlib
from decimal import Decimal
from uuid import uuid4

import pytest

from models.price_recommendation import PriceRecommendation
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.pricing_settings import PricingSettings
from models.product import Product
from models.user import User
from tests.test_r3b_gen_a_pricing_routes import (  # noqa: F401  fixtures and helpers
    NO_NEW_PRICE,
    _mock_core_config,
    _mock_core_logging,
    a_competitor,
    a_merchant,
    a_product,
    a_rule,
    api,
    app,
    ask,
    diagnose,
    no_store_reads,
    run_rule_test,
    save,
    session_factory,
    simulate,
    store,
    stored,
)

pytestmark = pytest.mark.timeout(300)

# A rule that halves the price of 40.00: every bound holds it.
HALVE = {
    "action": RuleAction.DECREASE_PERCENT,
    "action_value": Decimal("50.00"),
    "max_change_percent": Decimal("50.00"),
}


# ---------------------------------------------------------------------------
# The bound itself
# ---------------------------------------------------------------------------

# For a product at 40.00 that costs 30.00, and a margin of 10 %, unless the case says otherwise:
# the price asked for -> the one left.
BOUNDS = {
    "a price below the cost": ({}, "20.00", "33.00"),
    "a price above the cost, inside the margin": ({}, "32.99", "33.00"),
    "a price that keeps the margin": ({}, "33.00", "33.00"),
    "rounded up to the cent": ({"cost": "29.99"}, "20.00", "32.99"),  # 32.989
    "a margin with a fraction": ({"margin": "12.55"}, "20.00", "33.77"),  # 33.765
    "a higher minimum price": ({"min_price": "35.00"}, "20.00", "35.00"),
    "a lower minimum price": ({"min_price": "31.00"}, "20.00", "33.00"),
    "a maximum price just as high": ({"max_price": "33.00"}, "20.00", "33.00"),
    # The product's own price: there is nothing to recommend.
    "a maximum price below it": ({"max_price": "32.99"}, "20.00", "40.00"),
    "a maximum price below it, a price between them": ({"max_price": "32.00"}, "32.50", "40.00"),
    "a price that is too low already, lowered": ({"cost": "38.00"}, "39.00", "40.00"),
    "a price that is too low already, raised part of the way": ({"cost": "38.00"}, "41.00", "41.00"),
    "a price that is too low already, raised past it": ({"cost": "38.00"}, "45.00", "45.00"),
    "a price that is too low already, below the minimum price": (
        {"cost": "38.00", "min_price": "41.00"},
        "39.00",
        "41.00",
    ),
    "no cost": ({"cost": None}, "20.00", "20.00"),
    "a cost of nothing": ({"cost": "0.00"}, "20.00", "20.00"),
    "no margin asked for": ({"margin": "0.00"}, "20.00", "20.00"),
}


@pytest.mark.parametrize("whose", ["the product's bounds", "the rule's bounds", "a competitor's price alone"])
@pytest.mark.parametrize("case", BOUNDS)
def test_no_price_below_the_cost_and_the_margin(app, case, whose):
    given, asked, left = BOUNDS[case]
    cost, margin = given.get("cost", "30.00"), Decimal(given.get("margin", "10.00"))
    limits = {name: Decimal(given[name]) for name in ("min_price", "max_price") if name in given}
    product = Product(name="Serum", current_price=Decimal("40.00"), cost=None if cost is None else Decimal(cost))
    rule = PricingRule(name="Any", rule_type=RuleType.TIME_BASED, max_change_percent=Decimal("100.00"))
    for name, limit in limits.items():
        setattr(rule if whose == "the rule's bounds" else product, name, limit)

    if whose == "a competitor's price alone":
        fallback = importlib.import_module("services.pricing.competitor_fallback").CompetitorFallbackService(None)
        price = fallback._apply_constraints(Decimal(asked), product, margin)
    else:
        helpers = importlib.import_module("services.pricing.recommendation_helpers")
        price = helpers.BoundaryEnforcer.apply_boundaries(Decimal(asked), product, rule, margin)

    assert price == Decimal(left)


# ---------------------------------------------------------------------------
# A rule: what a generation recommends, the rule test and the simulation
# ---------------------------------------------------------------------------

# The merchant's margin, the product's fields, the rule's, and the price recommended at 40.00.
RECOMMENDED = {
    "the cost and 10 %, the margin nobody changed": ({}, {"cost": Decimal("30.00")}, HALVE, "33.00"),
    "the merchant's own margin": (
        {"min_margin_percent": Decimal("25.00")},
        {"cost": Decimal("30.00")},
        HALVE,
        "37.50",
    ),
    "a competitor's price": (
        {},
        {"cost": Decimal("35.00")},
        {"rule_type": RuleType.COMPETITOR_RELATIVE, "action": RuleAction.MATCH_COMPETITOR},
        "38.50",  # the competitor's 38.00 is too low
    ),
    "raised part of the way": ({}, {"cost": Decimal("40.00")}, {}, "42.00"),
    "no margin asked for": ({"min_margin_percent": Decimal("0.00")}, {"cost": Decimal("30.00")}, HALVE, "20.00"),
    "no cost known": ({}, {}, HALVE, "20.00"),
}


@pytest.mark.parametrize("case", RECOMMENDED)
async def test_a_rule_stops_at_the_margin(api, session_factory, case):
    settings, product_fields, rule_fields, price = RECOMMENDED[case]
    api.user_id = await a_merchant(session_factory, **settings)
    product_id = await a_product(session_factory, api.user_id, **product_fields)
    await a_competitor(session_factory, api.user_id, product_id)
    rule_id = await a_rule(session_factory, api.user_id, product_id=product_id, **rule_fields)

    tested = await run_rule_test(api, rule_id)
    simulated = await simulate(api, product_id)
    generated = await ask(api, "POST", f"/recommendations/generate/{product_id}")

    assert tested["calculated_price"] == price
    assert simulated["triggered_rules"][0]["calculated_price"] == price
    assert simulated["best_recommendation"]["recommended_price"] == float(price)
    assert generated["recommended_price"] == price


TOO_LOW = "The maximum price of {} is below 33.00, the lowest price that keeps your minimum margin of 10% on the cost of 30.00"

# The product's fields, the rule's, and what the rule test and the simulation add to "no new price".
NOTHING = {
    "too cheap already": ({"cost": Decimal("38.00")}, HALVE, ""),
    "the product's maximum is too low": (
        {"cost": Decimal("30.00"), "max_price": Decimal("32.00")},
        HALVE,
        f". {TOO_LOW.format('32.00')}",
    ),
    "the rule's maximum is too low": (
        {"cost": Decimal("30.00"), "max_price": Decimal("50.00")},
        {**HALVE, "max_price": Decimal("32.50")},
        f". {TOO_LOW.format('32.50')}",
    ),
}


@pytest.mark.parametrize("case", NOTHING)
async def test_a_rule_recommends_nothing_that_breaks_the_margin(api, session_factory, case):
    """A competitor at 30.00 would lower the price too: it is not asked in the rule's place."""
    product_fields, rule_fields, why = NOTHING[case]
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id, **product_fields)
    await a_competitor(session_factory, api.user_id, product_id, current_price=Decimal("30.00"))
    rule_id = await a_rule(session_factory, api.user_id, product_id=product_id, **rule_fields)

    tested = await run_rule_test(api, rule_id)
    simulated = await simulate(api, product_id)
    generated = await ask(api, "POST", f"/recommendations/generate/{product_id}")

    (rule,) = simulated["triggered_rules"]
    for answer in (tested, rule):
        assert (answer["would_trigger"], answer["calculated_price"]) == (True, None)
        assert answer["reason"] == f"{NO_NEW_PRICE}{why}"
    assert (simulated["best_recommendation"], generated) == (None, None)
    assert await stored(session_factory, PriceRecommendation) == []


async def test_a_rule_test_and_a_simulation_write_no_settings(api, session_factory):
    """A merchant without stored settings: the margin is the one a generation would store for them."""
    user = User(id=uuid4(), email="new@example.com", username="new", hashed_password="x", is_active=True)
    await save(session_factory, user)
    api.user_id = user.id
    product_id = await a_product(session_factory, user.id, cost=Decimal("30.00"))
    rule_id = await a_rule(session_factory, user.id, product_id=product_id, **HALVE)

    tested = await run_rule_test(api, rule_id)
    simulated = await simulate(api, product_id)

    assert (tested["calculated_price"], simulated["triggered_rules"][0]["calculated_price"]) == ("33.00", "33.00")
    assert await stored(session_factory, PricingSettings) == []


# ---------------------------------------------------------------------------
# A competitor's price alone
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "theirs", "price"),
    [
        pytest.param({"cost": Decimal("20.00")}, "30.00", "29.40", id="98 % of theirs keeps the margin"),
        pytest.param({"cost": Decimal("30.00")}, "30.00", "33.00", id="98 % of theirs does not"),
        pytest.param({"cost": Decimal("38.00")}, "30.00", None, id="too cheap already, not lowered"),
        pytest.param({"cost": Decimal("40.00")}, "60.00", "42.00", id="too cheap already, raised part of the way"),
        pytest.param(
            {"cost": Decimal("30.00"), "max_price": Decimal("32.00")}, "30.00", None, id="the maximum is too low"
        ),
        pytest.param({}, "30.00", "29.40", id="no cost known"),
    ],
)
async def test_a_competitors_price_alone_stops_at_the_margin(api, session_factory, fields, theirs, price):
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id, **fields)
    await a_competitor(session_factory, api.user_id, product_id, current_price=Decimal(theirs))

    generated = await ask(api, "POST", f"/recommendations/generate/{product_id}")

    assert (generated and generated["recommended_price"]) == price


# ---------------------------------------------------------------------------
# The diagnosis
# ---------------------------------------------------------------------------


def about_the_margin(diagnosis: dict) -> set[str]:
    return {issue for issue in diagnosis["issues"] if "MARGIN" in issue}


async def test_the_diagnosis_names_a_maximum_price_below_the_margin(api, session_factory):
    """The product's maximum counts where a rule has none, and for a competitor's price alone. An
    inactive rule recommends nothing anyway."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(
        session_factory, api.user_id, cost=Decimal("30.00"), max_price=Decimal("32.00"), category="Skin"
    )
    for name, fields in {
        "Without": {},
        "Too low": {"max_price": Decimal("31.00")},
        "High enough": {"max_price": Decimal("33.00")},
        "Inactive": {"is_active": False},
    }.items():
        await a_rule(session_factory, api.user_id, name, product_id=product_id, **fields)

    body = await diagnose(api, product_id)

    assert about_the_margin(body) == {
        f"MARGIN_ABOVE_MAX_PRICE: Rule 'Without' gives no recommendation. {TOO_LOW.format('32.00')}",
        f"MARGIN_ABOVE_MAX_PRICE: Rule 'Too low' gives no recommendation. {TOO_LOW.format('31.00')}",
        f"MARGIN_ABOVE_MAX_PRICE: A competitor's price alone gives no recommendation. {TOO_LOW.format('32.00')}",
    }


@pytest.mark.parametrize(
    ("price", "issues"),
    [
        ("33.01", set()),
        ("33.00", {"33.00"}),
        ("20.00", {"20.00"}),
    ],
    ids=["above it", "just at it", "below it"],
)
async def test_the_diagnosis_says_when_the_price_cannot_go_lower(api, session_factory, price, issues):
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id, cost=Decimal("30.00"), current_price=Decimal(price))

    body = await diagnose(api, product_id)

    assert about_the_margin(body) == {
        f"PRICE_AT_MARGIN_FLOOR: Your price of {shown} is not above 33.00, the lowest price that keeps your minimum "
        "margin of 10% on the cost of 30.00, so only a higher price is recommended"
        for shown in issues
    }


async def test_the_diagnosis_says_nothing_of_a_margin_without_a_cost(api, session_factory):
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id, max_price=Decimal("32.00"))

    assert about_the_margin(await diagnose(api, product_id)) == set()
