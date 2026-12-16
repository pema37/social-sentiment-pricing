"""
BoundaryEnforcer.apply_boundaries keeps a recommended price inside min/max (fixed 2026-12-11,
pricing-r3-6, area push).

It clamped the price to min/max first and then capped the change at max_change_percent of the
current price, so the cap could move the price back out of the bounds: a product at 30.00
whose minimum the merchant raised to 40.00, with a 10 % cap, got a recommendation of 33.00.
CLAUDE.md: never recommend below min_price or above max_price. Every apply then refused it
(OUT_OF_BOUNDS), and the same price came back after each expiry. The cap is applied first now
and the bounds last: the bound wins over the cap.

A rule bound with a fraction of a cent (40.005) no longer lets the rounding to the cent take the
price past it (TestBoundsWithMoreDecimalsThanCents).

Pure functions: the product and the rule are plain objects with the fields the helper reads.
"""

import importlib
import sys
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from types import SimpleNamespace

import pytest


@pytest.fixture
def enforcer(monkeypatch):
    """BoundaryEnforcer from a fresh import (tests/test_recommendation_helpers.py imports the
    module with stand-ins for models.*); the cached copy is put back afterwards."""
    name = "services.pricing.recommendation_helpers"
    parent = importlib.import_module("services.pricing")
    monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setattr(
        parent, "recommendation_helpers", getattr(parent, "recommendation_helpers", None), raising=False
    )
    return importlib.import_module(name).BoundaryEnforcer


def product(current, min_price=None, max_price=None):
    return SimpleNamespace(
        current_price=Decimal(current),
        min_price=None if min_price is None else Decimal(min_price),
        max_price=None if max_price is None else Decimal(max_price),
    )


def rule(max_change="10", min_price=None, max_price=None):
    return SimpleNamespace(
        max_change_percent=Decimal(max_change),
        min_price=None if min_price is None else Decimal(min_price),
        max_price=None if max_price is None else Decimal(max_price),
    )


class TestTheBoundWinsOverTheCap:
    def test_a_raised_minimum_is_recommended_not_the_capped_price(self, enforcer):
        """The reviewer's case: 30.00 -> 40.00 although the cap allows 33.00 at most."""
        price = enforcer.apply_boundaries(Decimal("35.00"), product("30.00", min_price="40.00"), rule("10"))

        assert price == Decimal("40.00")

    def test_a_lowered_maximum_is_recommended_not_the_capped_price(self, enforcer):
        """50.00 with a maximum of 40.00 and a 10 % cap: 40.00, not 45.00."""
        price = enforcer.apply_boundaries(Decimal("60.00"), product("50.00", max_price="40.00"), rule("10"))

        assert price == Decimal("40.00")

    def test_a_decrease_stops_at_the_maximum_too(self, enforcer):
        """The rule asks for 30.00 from 50.00 under a maximum of 40.00: the cap gives 45.00."""
        price = enforcer.apply_boundaries(Decimal("30.00"), product("50.00", max_price="40.00"), rule("10"))

        assert price == Decimal("40.00")

    def test_an_increase_stops_at_the_minimum_too(self, enforcer):
        """The rule asks for 60.00 from 30.00 above a minimum of 40.00: the cap gives 33.00."""
        price = enforcer.apply_boundaries(Decimal("60.00"), product("30.00", min_price="40.00"), rule("10"))

        assert price == Decimal("40.00")

    @pytest.mark.parametrize(
        ("current", "asked", "rule_bounds", "expected"),
        [
            ("30.00", "35.00", {"min_price": "40.00"}, Decimal("40.00")),  # the rule's minimum
            ("50.00", "60.00", {"max_price": "40.00"}, Decimal("40.00")),  # the rule's maximum
        ],
        ids=["rule minimum", "rule maximum"],
    )
    def test_the_rules_bounds_win_over_the_cap_as_well(self, enforcer, current, asked, rule_bounds, expected):
        price = enforcer.apply_boundaries(Decimal(asked), product(current), rule("10", **rule_bounds))

        assert price == expected


class TestEverythingElseIsAsBefore:
    def test_the_cap_still_limits_a_price_inside_the_bounds(self, enforcer):
        price = enforcer.apply_boundaries(
            Decimal("150.00"), product("100.00", min_price="50.00", max_price="200.00"), rule("10")
        )

        assert price == Decimal("110.00")

    def test_a_price_below_the_minimum_is_raised_to_it(self, enforcer):
        price = enforcer.apply_boundaries(Decimal("50.00"), product("100.00", min_price="95.00"), rule("10"))

        assert price == Decimal("95.00")

    def test_a_rule_bound_takes_the_place_of_the_products(self, enforcer):
        """As before: the rule's minimum replaces the product's (30.00 instead of 45.00)."""
        price = enforcer.apply_boundaries(
            Decimal("35.00"), product("40.00", min_price="45.00"), rule("20", min_price="30.00")
        )

        assert price == Decimal("35.00")

    def test_the_price_is_rounded_half_up_to_the_cent(self, enforcer):
        price = enforcer.apply_boundaries(Decimal("100.005"), product("100.00"), rule("50"))

        assert price == Decimal("100.01")

    def test_no_bounds_and_a_wide_cap_keep_the_price(self, enforcer):
        assert enforcer.apply_boundaries(Decimal("110"), product("100"), rule("50")) == Decimal("110.00")


class TestBoundsWithMoreDecimalsThanCents:
    """
    A rule's min_price/max_price can hold fractions of a cent: the column is a plain NUMERIC
    (Numeric(scale=2) without a precision renders so on Postgres) and the API takes any decimal.
    The price was clamped to such a bound and then rounded half up to the cent, which could take
    it past the bound (40.005 -> 40.01), and every apply refused it (OUT_OF_BOUNDS: _check_bounds
    compares with the bound as stored). The result is now a whole cent inside the bounds: the
    price is rounded first, then held between the minimum rounded up to the cent and the maximum
    rounded down (found 2026-12-11 by the round-2b verifier of area push).
    """

    def test_a_maximum_with_a_fraction_of_a_cent_is_not_exceeded(self, enforcer):
        """The verifier's probe: 50.00 from 45.00 (50 % cap) under a rule maximum of 40.005 gave 40.01."""
        price = enforcer.apply_boundaries(Decimal("50.00"), product("45.00"), rule("50", max_price="40.005"))

        assert price == Decimal("40.00")

    def test_a_minimum_with_a_fraction_of_a_cent_is_not_undercut(self, enforcer):
        """The verifier's probe: 30.00 above a rule minimum of 40.004 gave 40.00."""
        price = enforcer.apply_boundaries(Decimal("30.00"), product("35.00"), rule("50", min_price="40.004"))

        assert price == Decimal("40.01")

    def test_a_price_inside_the_maximum_is_not_rounded_past_it(self, enforcer):
        """40.006 is under the maximum 40.009, but rounded half up it is 40.01, above it."""
        price = enforcer.apply_boundaries(Decimal("40.006"), product("40.00"), rule("10", max_price="40.009"))

        assert price == Decimal("40.00")

    @pytest.mark.parametrize(
        ("asked", "current", "min_price", "max_price"),
        [
            ("50.00", "45.00", None, "40.005"),
            ("30.00", "35.00", "40.004", None),
            ("40.006", "40.00", None, "40.009"),
            ("39.991", "40.00", "39.995", "40.025"),
            ("40.024", "40.00", "39.995", "40.025"),
            ("12.345", "12.00", "12.3401", "12.3499"),  # no whole cent inside: none of them is checked
        ],
    )
    def test_the_result_is_a_whole_cent_inside_the_bounds_whenever_there_is_one(
        self, enforcer, asked, current, min_price, max_price
    ):
        price = enforcer.apply_boundaries(
            Decimal(asked), product(current), rule("50", min_price=min_price, max_price=max_price)
        )

        assert price == price.quantize(Decimal("0.01"))
        has_a_cent_inside = (
            min_price is None
            or max_price is None
            or Decimal(min_price).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
            <= Decimal(max_price).quantize(Decimal("0.01"), rounding=ROUND_FLOOR)
        )
        if has_a_cent_inside:
            # What ApprovalService._check_bounds compares with: the bounds as stored.
            assert min_price is None or price >= Decimal(min_price)
            assert max_price is None or price <= Decimal(max_price)
