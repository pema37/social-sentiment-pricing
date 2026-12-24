"""
Unit tests for Shopify Billing plan configuration.

Covers SHOPIFY_PLANS structure/prices/trial/interval, ShopifySubscribeRequest and
ShopifyPlanChangeRequest validation, price alignment with TIER_LIMITS_STR, the
plan list served by GET /shopify/billing/plans, and that every billing route asks the
billing service on behalf of the signed-in user (never by shop name alone).

Shopify billing has three tiers: Free ($0), Starter ($29) and Professional ($99).
Free is listed in SHOPIFY_PLANS so it can be displayed and requested, but it never
becomes a Shopify charge — ShopifyBillingService.create_subscription() short-circuits
it into a local downgrade.
"""

import importlib.util
import sys
from decimal import Decimal
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

# Both modules are imported for real: schemas.shopify_billing is plain Pydantic and
# models.subscription only declares a table, so neither needs a database connection.
# (Stubbing sqlalchemy/sqlmodel breaks `import schemas`, and evicting
# models.subscription from sys.modules to re-import it re-declares the
# `subscriptions` table, which SQLAlchemy rejects.)
from models.subscription import TIER_LIMITS_STR
from schemas.shopify_billing import (
    SHOPIFY_PLANS,
    ShopifyBillingStatusResponse,
    ShopifyCancelRequest,
    ShopifyCancelResponse,
    ShopifyPlanChangeRequest,
    ShopifySubscribeRequest,
    ShopifySubscribeResponse,
)

_BILLING_ROUTES_PATH = (
    Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "integrations" / "shopify_billing.py"
)


def _paid_plans():
    """Every plan that is billed through Shopify, i.e. everything except the $0 Free tier."""
    return {tier: plan for tier, plan in SHOPIFY_PLANS.items() if tier != "free"}


def _stub_module(name, **attributes):
    module = ModuleType(name)
    for attr, value in attributes.items():
        setattr(module, attr, value)
    return module


def _load_billing_routes():
    """
    Load api/v1/routes/integrations/shopify_billing.py on its own.

    Importing it as a package member would run api/v1/routes/__init__.py and with it
    every router in the app. GET /plans touches neither the DB, auth, the rate limiter
    nor the billing service, so those collaborators are stubbed while the file loads;
    the schemas it serialises are the real ones.
    """

    def _not_used_by_plans():
        raise AssertionError("GET /plans has no dependencies")

    class _Limiter:
        def limit(self, _rate):
            return lambda endpoint: endpoint

    stubs = {
        "core.config": _stub_module("core.config", settings=object()),
        "core.deps": _stub_module("core.deps", get_current_user=_not_used_by_plans),
        "core.rate_limit": _stub_module(
            "core.rate_limit", READ_RATE_LIMIT="60/minute", WRITE_RATE_LIMIT="20/minute", limiter=_Limiter()
        ),
        "db.session": _stub_module("db.session", get_session=_not_used_by_plans),
        "models.user": _stub_module("models.user", User=type("User", (), {})),
        "services.integration.shopify_billing": _stub_module(
            "services.integration.shopify_billing", ShopifyBillingService=type("ShopifyBillingService", (), {})
        ),
    }
    originals = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location("shopify_billing_routes_isolated", _BILLING_ROUTES_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        for name, original in originals.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original
    return module


# =============================================================================
# SHOPIFY_PLANS — structure and keys
# =============================================================================


class TestShopifyPlansKeys:
    def test_shopify_plans_keys(self):
        """Free, starter and professional — enterprise must be absent."""
        assert set(SHOPIFY_PLANS.keys()) == {"free", "starter", "professional"}

    def test_no_enterprise_key(self):
        assert "enterprise" not in SHOPIFY_PLANS

    def test_free_plan_has_no_charge(self):
        """Free tier has no Shopify charge: it is listed at $0 and is the only plan that costs nothing."""
        assert Decimal(SHOPIFY_PLANS["free"].price_amount) == 0
        for tier, plan in _paid_plans().items():
            assert Decimal(plan.price_amount) > 0, f"{tier} is a paid plan and must carry a price"

    def test_paid_plans_are_starter_and_professional(self):
        """Only starter and professional are billed through Shopify."""
        assert set(_paid_plans()) == {"starter", "professional"}

    def test_plan_count(self):
        assert len(SHOPIFY_PLANS) == 3

    def test_plan_tier_matches_key(self):
        """Each plan is filed under its own tier, so listing the plans yields every tier exactly once."""
        for key, plan in SHOPIFY_PLANS.items():
            assert plan.tier == key


# =============================================================================
# SHOPIFY_PLANS — prices
# =============================================================================


class TestShopifyPlanPrices:
    def test_shopify_plans_have_correct_prices(self):
        assert SHOPIFY_PLANS["free"].price_amount == "0.00"
        assert SHOPIFY_PLANS["starter"].price_amount == "29.00"
        assert SHOPIFY_PLANS["professional"].price_amount == "99.00"


# =============================================================================
# SHOPIFY_PLANS — trial days
# =============================================================================


class TestShopifyPlanTrialDays:
    def test_shopify_plans_have_trial_days(self):
        """All paid plans must offer a 14-day free trial."""
        for tier, plan in _paid_plans().items():
            assert plan.trial_days == 14, f"{tier} plan trial_days should be 14, got {plan.trial_days}"

    def test_free_plan_has_no_trial(self):
        """There is nothing to trial on the $0 plan."""
        assert SHOPIFY_PLANS["free"].trial_days == 0


# =============================================================================
# SHOPIFY_PLANS — billing interval
# =============================================================================


class TestShopifyPlanInterval:
    def test_shopify_plans_interval(self):
        """All plans must bill monthly (EVERY_30_DAYS)."""
        for tier, plan in SHOPIFY_PLANS.items():
            assert plan.interval == "EVERY_30_DAYS", (
                f"{tier} plan interval should be EVERY_30_DAYS, got {plan.interval}"
            )


# =============================================================================
# SHOPIFY_PLANS — currency
# =============================================================================


class TestShopifyPlanCurrency:
    def test_all_plans_usd(self):
        for tier, plan in SHOPIFY_PLANS.items():
            assert plan.currency_code == "USD", f"{tier} should be USD"


# =============================================================================
# ShopifySubscribeRequest — validation
# =============================================================================


class TestShopifySubscribeRequestValidTiers:
    def test_shopify_subscribe_request_valid_tiers(self):
        """starter and professional are valid tier values."""
        req_starter = ShopifySubscribeRequest(tier="starter", shop_domain=None)
        assert req_starter.tier == "starter"

        req_pro = ShopifySubscribeRequest(tier="professional", shop_domain=None)
        assert req_pro.tier == "professional"

    def test_accepts_free_tier(self):
        """free is a valid subscribe tier: the service downgrades locally instead of creating a charge."""
        req = ShopifySubscribeRequest(tier="free", shop_domain=None)
        assert req.tier == "free"

    def test_every_listed_plan_can_be_requested(self):
        """The tiers the request accepts and the plans on offer must not drift apart."""
        for tier in SHOPIFY_PLANS:
            assert ShopifySubscribeRequest(tier=tier).tier == tier

    def test_starter_no_shop_domain(self):
        req = ShopifySubscribeRequest(tier="starter")
        assert req.shop_domain is None

    def test_professional_with_shop_domain(self):
        req = ShopifySubscribeRequest(tier="professional", shop_domain="mystore.myshopify.com")
        assert req.shop_domain == "mystore.myshopify.com"


class TestShopifySubscribeRequestRejectsEnterprise:
    def test_shopify_subscribe_request_rejects_enterprise(self):
        """enterprise is no longer a valid tier — Pydantic must reject it."""
        with pytest.raises(ValidationError):
            ShopifySubscribeRequest(tier="enterprise", shop_domain=None)

    def test_rejects_unknown_tier(self):
        with pytest.raises(ValidationError):
            ShopifySubscribeRequest(tier="unknown", shop_domain=None)

    def test_rejects_empty_tier(self):
        with pytest.raises(ValidationError):
            ShopifySubscribeRequest(tier="", shop_domain=None)


# =============================================================================
# ShopifyPlanChangeRequest — validation
# =============================================================================


class TestShopifyPlanChangeRequest:
    def test_accepts_every_listed_plan(self):
        """Upgrades, downgrades and the downgrade to free all go through change-plan."""
        for tier in SHOPIFY_PLANS:
            assert ShopifyPlanChangeRequest(new_tier=tier).new_tier == tier

    def test_rejects_enterprise(self):
        with pytest.raises(ValidationError):
            ShopifyPlanChangeRequest(new_tier="enterprise")

    def test_rejects_unknown_tier(self):
        with pytest.raises(ValidationError):
            ShopifyPlanChangeRequest(new_tier="unknown")


# =============================================================================
# SHOPIFY_PLANS — price alignment with TIER_LIMITS_STR
# =============================================================================


class TestShopifyPlansAlignWithTierLimits:
    def test_shopify_plans_align_with_tier_limits(self):
        """SHOPIFY_PLANS prices must match TIER_LIMITS_STR so the two sources of truth never drift apart."""
        assert SHOPIFY_PLANS["free"].price_amount == TIER_LIMITS_STR["free"]["price"]
        assert SHOPIFY_PLANS["starter"].price_amount == TIER_LIMITS_STR["starter"]["price"]
        assert SHOPIFY_PLANS["professional"].price_amount == TIER_LIMITS_STR["professional"]["price"]

    def test_product_limits_align_with_tier_limits(self):
        """The product limit advertised for a plan must be the limit that tier actually gets."""
        for tier, plan in SHOPIFY_PLANS.items():
            assert plan.product_limit == TIER_LIMITS_STR[tier]["products"], f"{tier} product limit drifted"


# =============================================================================
# GET /shopify/billing/plans — the list the billing page renders
# =============================================================================


class TestListShopifyPlansEndpoint:
    @pytest.mark.asyncio
    async def test_lists_each_tier_exactly_once(self):
        """One card per tier: Free must not be listed twice now that it lives in SHOPIFY_PLANS."""
        response = await _load_billing_routes().list_shopify_plans()

        assert [plan.tier for plan in response.plans] == ["free", "starter", "professional"]

    @pytest.mark.asyncio
    async def test_plans_mirror_shopify_plans(self):
        """What the merchant is shown is exactly what SHOPIFY_PLANS (and so the Billing API) charges."""
        response = await _load_billing_routes().list_shopify_plans()

        assert len(response.plans) == len(SHOPIFY_PLANS)
        for info in response.plans:
            config = SHOPIFY_PLANS[info.tier]
            assert info.name == config.name
            assert info.price_monthly == float(config.price_amount)
            assert info.trial_days == config.trial_days
            assert info.product_limit == config.product_limit
            assert info.features == config.features


# =============================================================================
# The authenticated routes: always on behalf of the caller
# =============================================================================
#
# A request may name a shop (shop_domain). The billing service only resolves an
# integration owned by the user it is given, so a route that left the user out would
# either find nothing or, as before 2026-11-30, find whoever owns the named shop. Each
# route below must therefore pass the signed-in user's id along with the shop name.
# The service is a recording stand-in; its own lookup is tested in
# tests/test_shopify_billing_service.py and, against a real database, in
# tests/integration_security/test_billing_ownership.py.

OTHER_SHOP = "somebody-elses-store.myshopify.com"


class _RecordingBillingService:
    """Stands in for ShopifyBillingService: remembers how each method was called."""

    calls: list

    def __init__(self, db):
        self.db = db

    async def create_subscription(self, **kwargs):
        self.calls.append(("create_subscription", kwargs))
        return ShopifySubscribeResponse(success=True, tier=kwargs["tier"], message="ok")

    async def verify_subscription(self, **kwargs):
        self.calls.append(("verify_subscription", kwargs))
        return False, None, None

    async def get_subscription_status(self, **kwargs):
        self.calls.append(("get_subscription_status", kwargs))
        return ShopifyBillingStatusResponse(has_active_subscription=False)

    async def cancel_subscription(self, **kwargs):
        self.calls.append(("cancel_subscription", kwargs))
        return ShopifyCancelResponse(success=True, message="ok")

    async def _leaves_the_store_open(self, **kwargs):
        self.calls.append(("_leaves_the_store_open", kwargs))
        return False

    async def _get_shopify_integration(self, **kwargs):
        self.calls.append(("_get_shopify_integration", kwargs))
        return None


class TestRoutesActForTheSignedInUser:
    @pytest.fixture
    def billing(self):
        routes = _load_billing_routes()
        calls = []
        routes.ShopifyBillingService = type("RecordingBillingService", (_RecordingBillingService,), {"calls": calls})
        user = SimpleNamespace(id=uuid4())
        return SimpleNamespace(routes=routes, calls=calls, user=user, db=object())

    @pytest.mark.asyncio
    async def test_subscribe(self, billing):
        data = ShopifySubscribeRequest(tier="starter", shop_domain=OTHER_SHOP)

        await billing.routes.create_shopify_subscription(
            request=None, data=data, db=billing.db, current_user=billing.user
        )

        assert billing.calls == [
            ("create_subscription", {"tier": "starter", "user_id": billing.user.id, "shop_domain": OTHER_SHOP})
        ]

    @pytest.mark.asyncio
    async def test_change_plan(self, billing):
        data = ShopifyPlanChangeRequest(new_tier="free", shop_domain=OTHER_SHOP)

        await billing.routes.change_shopify_plan(request=None, data=data, db=billing.db, current_user=billing.user)

        assert billing.calls == [
            ("create_subscription", {"tier": "free", "user_id": billing.user.id, "shop_domain": OTHER_SHOP})
        ]

    @pytest.mark.asyncio
    async def test_cancel(self, billing):
        data = ShopifyCancelRequest(prorate=False, shop_domain=OTHER_SHOP)

        await billing.routes.cancel_shopify_subscription(
            request=None, data=data, db=billing.db, current_user=billing.user
        )

        assert billing.calls == [
            ("cancel_subscription", {"prorate": False, "user_id": billing.user.id, "shop_domain": OTHER_SHOP})
        ]

    @pytest.mark.asyncio
    async def test_status(self, billing):
        await billing.routes.get_shopify_billing_status(
            request=None, shop_domain=OTHER_SHOP, db=billing.db, current_user=billing.user
        )

        assert billing.calls == [("get_subscription_status", {"user_id": billing.user.id, "shop_domain": OTHER_SHOP})]

    @pytest.mark.asyncio
    async def test_verify(self, billing):
        data = billing.routes.ShopifyVerifyRequest(charge_id="123", shop_domain=OTHER_SHOP)

        response = await billing.routes.verify_shopify_charge(
            request=None, data=data, db=billing.db, current_user=billing.user
        )

        assert billing.calls == [
            ("verify_subscription", {"charge_id": "123", "shop_domain": OTHER_SHOP, "user_id": billing.user.id})
        ]
        assert response.success is False

    @pytest.mark.asyncio
    async def test_verify_without_a_shop_looks_up_the_callers_own_integration(self, billing):
        data = billing.routes.ShopifyVerifyRequest(charge_id="123")

        response = await billing.routes.verify_shopify_charge(
            request=None, data=data, db=billing.db, current_user=billing.user
        )

        assert billing.calls == [  # and no verification
            ("_leaves_the_store_open", {"user_id": billing.user.id, "shop_domain": None}),
            ("_get_shopify_integration", {"user_id": billing.user.id}),
        ]
        assert (response.success, response.status) == (False, "error")
