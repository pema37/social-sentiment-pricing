"""
ShopifyBillingService.create_subscription(): the Free tier never becomes a Shopify charge.

Free has been an entry of SHOPIFY_PLANS since b0b1a24 (so the plan list can show
it), which leaves the early return for ``tier == "free"`` as the only thing between
"Downgrade to Free" and a $0 appSubscriptionCreate. Nothing covered that return.

The collaborators that would reach the database or Shopify are replaced on the
instance; create_subscription() itself is the real method. The replacements are
autospecced from the real methods, so a call the real method would reject (a
renamed keyword, a missing argument) fails here as well, and so does awaiting a
method that is no longer a coroutine.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, create_autospec
from uuid import uuid4

import pytest

from schemas.shopify_billing import ShopifyBillingStatusResponse, ShopifyCancelResponse
from services.integration.shopify_billing import BillingReconnectRequiredError, ShopifyBillingService

NO_SUBSCRIPTION = ShopifyBillingStatusResponse(has_active_subscription=False)
ACTIVE_SUBSCRIPTION = ShopifyBillingStatusResponse(
    has_active_subscription=True,
    tier="starter",
    shopify_subscription_id="gid://shopify/AppSubscription/1",
)
CANCELLED = ShopifyCancelResponse(success=True, message="Subscription cancelled successfully.", status="cancelled")


def _service(*, integration, status=NO_SUBSCRIPTION, unreadable=None, cancelled=CANCELLED):
    """
    `status`, `unreadable`: what reading the subscription from Shopify gives
    (_read_subscription_status, which the Free tier reads it through since BUG-488: it tells
    "no subscription" from "could not read"); `cancelled`: what cancel_subscription answers.
    """
    svc = ShopifyBillingService(session=AsyncMock())
    svc.shopify = MagicMock()
    svc.shopify._graphql = AsyncMock(side_effect=AssertionError("no Shopify call is expected"))
    for name in (
        "_get_shopify_integration",
        "_read_subscription_status",
        "get_subscription_status",
        "cancel_subscription",
        "_downgrade_local_subscription",
        "_leaves_the_store_open",
        "_plan_paid_elsewhere",
    ):
        setattr(svc, name, create_autospec(getattr(svc, name)))
    svc._get_shopify_integration.return_value = integration
    svc._read_subscription_status.return_value = (status, unreadable)
    svc.get_subscription_status.return_value = status
    svc.cancel_subscription.return_value = cancelled
    # One store, which pays: none of the cases of tests/integration_security/test_billing_several_stores.py.
    svc._leaves_the_store_open.return_value = False
    svc._plan_paid_elsewhere.return_value = (None, None)
    return svc


class TestFreeTier:
    @pytest.mark.asyncio
    async def test_without_a_shopify_subscription_it_downgrades_locally(self):
        integration = MagicMock(name="integration")
        svc = _service(integration=integration)
        user_id = uuid4()

        response = await svc.create_subscription("free", user_id=user_id)

        assert response.success is True
        assert response.tier == "free"
        assert response.confirmation_url is None  # nothing for the merchant to approve
        assert response.shopify_subscription_id is None
        svc._downgrade_local_subscription.assert_awaited_once_with(integration)
        svc.cancel_subscription.assert_not_awaited()
        svc.shopify._graphql.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_with_an_active_shopify_subscription_it_cancels_that_one(self):
        svc = _service(integration=MagicMock(name="integration"), status=ACTIVE_SUBSCRIPTION)
        user_id = uuid4()

        response = await svc.create_subscription("free", user_id=user_id, shop_domain="shop.myshopify.com")

        assert response.success is True
        assert response.tier == "free"
        assert response.confirmation_url is None
        svc.cancel_subscription.assert_awaited_once_with(
            prorate=True, user_id=user_id, shop_domain="shop.myshopify.com"
        )
        svc._downgrade_local_subscription.assert_not_awaited()  # cancel_subscription does it
        svc.shopify._graphql.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_when_the_cancellation_fails_it_says_so_and_changes_nothing(self):
        """BUG-488: it answered "Downgraded to free tier." whatever cancel_subscription answered."""
        refused = ShopifyCancelResponse(success=False, message="Shopify did not confirm that ...")
        svc = _service(integration=MagicMock(name="integration"), status=ACTIVE_SUBSCRIPTION, cancelled=refused)

        response = await svc.create_subscription("free", user_id=uuid4())

        assert (response.success, response.tier, response.message) == (False, "free", refused.message)
        svc.cancel_subscription.assert_awaited_once()
        svc._downgrade_local_subscription.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_when_shopify_cannot_be_read_it_changes_nothing(self):
        """BUG-488: a failed read answered "no active subscription", and the merchant was moved to free."""
        svc = _service(integration=MagicMock(name="integration"), unreadable="Could not check ...")

        response = await svc.create_subscription("free", user_id=uuid4())

        assert (response.success, response.tier, response.message) == (False, "free", "Could not check ...")
        svc.cancel_subscription.assert_not_awaited()
        svc._downgrade_local_subscription.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_when_the_stored_token_cannot_be_used_it_asks_to_reconnect_and_changes_nothing(self):
        """BUG-507: reading the subscription raised past the change to Free, a 500."""
        svc = _service(integration=MagicMock(name="integration"))
        svc._read_subscription_status.side_effect = BillingReconnectRequiredError(
            SimpleNamespace(id=uuid4(), store_url="shop.myshopify.com")
        )

        response = await svc.create_subscription("free", user_id=uuid4())

        assert (response.success, response.tier, response.message) == (
            False,
            "free",
            ShopifyBillingService.RECONNECT_REQUIRED_MESSAGE,
        )
        svc.cancel_subscription.assert_not_awaited()
        svc._downgrade_local_subscription.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_without_an_integration_it_fails_and_changes_nothing(self):
        svc = _service(integration=None)

        response = await svc.create_subscription("free", user_id=uuid4())

        assert response.success is False
        assert response.tier == "free"
        svc._read_subscription_status.assert_not_awaited()
        svc.get_subscription_status.assert_not_awaited()
        svc.cancel_subscription.assert_not_awaited()
        svc._downgrade_local_subscription.assert_not_awaited()
        svc.shopify._graphql.assert_not_awaited()


class TestUnknownTier:
    @pytest.mark.asyncio
    async def test_is_rejected_before_any_lookup_or_shopify_call(self):
        svc = _service(integration=MagicMock(name="integration"))

        response = await svc.create_subscription("enterprise", user_id=uuid4())

        assert response.success is False
        assert response.tier == "enterprise"
        assert "Invalid tier" in response.message
        svc._get_shopify_integration.assert_not_awaited()
        svc._leaves_the_store_open.assert_not_awaited()
        svc.shopify._graphql.assert_not_awaited()


# ---------------------------------------------------------------------------
# Whose integration? The caller's own, and only that.
# ---------------------------------------------------------------------------
#
# _get_shopify_integration() used to try the shop_domain a request named first, with no
# owner condition: a signed-in user who named another merchant's shop got that
# merchant's integration and access token. Here the lookup itself is the real method and
# the session is a stand-in that hands back "the rows this user owns". That the query
# asks the database for the caller's rows only is proved against a real database in
# tests/integration_security/test_billing_ownership.py.


def _lookup_service(owned_rows):
    """A service whose session answers every query with `owned_rows` (the caller's active Shopify integrations)."""
    result = MagicMock(name="result")
    result.scalars.return_value.all.return_value = list(owned_rows)
    session = MagicMock(name="session")
    session.execute = AsyncMock(return_value=result)
    return ShopifyBillingService(session=session), session


def _row(store_url):
    return SimpleNamespace(store_url=store_url)


class TestIntegrationLookup:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("shop_domain", [None, "victim.myshopify.com"])
    async def test_without_a_user_nothing_is_found_and_nothing_is_queried(self, shop_domain):
        svc, session = _lookup_service([_row("victim.myshopify.com")])

        assert await svc._get_shopify_integration(user_id=None, shop_domain=shop_domain) is None
        session.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_without_a_shop_name_it_is_the_users_integration(self):
        first, second = _row("first.myshopify.com"), _row("second.myshopify.com")
        svc, session = _lookup_service([first, second])

        assert await svc._get_shopify_integration(user_id=uuid4()) is first
        session.execute.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "named", ["second.myshopify.com", "https://second.myshopify.com/", "Second.MyShopify.com", "second"]
    )
    async def test_a_shop_name_chooses_among_the_users_own_integrations(self, named):
        first, second = _row("first.myshopify.com"), _row("https://second.myshopify.com")
        svc, _session = _lookup_service([first, second])

        assert await svc._get_shopify_integration(user_id=uuid4(), shop_domain=named) is second

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "named", ["victim.myshopify.com", "attacker.example", "first.myshopify.com.attacker.example"]
    )
    async def test_a_shop_that_is_not_the_users_is_not_found_and_there_is_no_fallback(self, named):
        """Not even to one of the user's own shops: they asked about another one."""
        svc, _session = _lookup_service([_row("first.myshopify.com"), _row("second.myshopify.com")])

        assert await svc._get_shopify_integration(user_id=uuid4(), shop_domain=named) is None


class TestEveryOperationLooksUpForTheCaller:
    """Each public method hands the lookup the user it was called for; none looks up by shop alone."""

    @pytest.mark.asyncio
    async def test_verify_subscription(self):
        svc = _service(integration=None)
        user_id = uuid4()

        outcome = await svc.verify_subscription("123", "shop.myshopify.com", user_id=user_id)

        assert outcome == (False, None, None)
        svc._get_shopify_integration.assert_awaited_once_with(user_id=user_id, shop_domain="shop.myshopify.com")
        svc.shopify._graphql.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_verify_subscription_without_a_user_verifies_nothing(self):
        svc, session = _lookup_service([_row("shop.myshopify.com")])
        svc.shopify = MagicMock()
        svc.shopify._graphql = AsyncMock(side_effect=AssertionError("no Shopify call is expected"))

        assert await svc.verify_subscription("123", "shop.myshopify.com") == (False, None, None)
        session.execute.assert_not_awaited()
        svc.shopify._graphql.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_get_subscription_status(self):
        svc = ShopifyBillingService(session=AsyncMock())
        svc.shopify = MagicMock()
        svc.shopify._graphql = AsyncMock(side_effect=AssertionError("no Shopify call is expected"))
        svc._get_shopify_integration = create_autospec(svc._get_shopify_integration, return_value=None)
        user_id = uuid4()

        status = await svc.get_subscription_status(user_id=user_id, shop_domain="shop.myshopify.com")

        assert status.has_active_subscription is False
        svc._get_shopify_integration.assert_awaited_once_with(user_id, "shop.myshopify.com")

    @pytest.mark.asyncio
    async def test_cancel_subscription(self):
        # Reads the subscription through _read_subscription_status, as the change to Free does
        # (BUG-507: an answer it could not read was "No active Shopify subscription to cancel.").
        svc = ShopifyBillingService(session=AsyncMock())
        svc.shopify = MagicMock()
        svc.shopify._graphql = AsyncMock(side_effect=AssertionError("no Shopify call is expected"))
        svc._get_shopify_integration = create_autospec(svc._get_shopify_integration, return_value=None)
        svc._read_subscription_status = create_autospec(
            svc._read_subscription_status, return_value=(ACTIVE_SUBSCRIPTION, None)
        )
        user_id = uuid4()

        response = await svc.cancel_subscription(user_id=user_id, shop_domain="shop.myshopify.com")

        assert response.success is False  # the user has no such integration
        svc._read_subscription_status.assert_awaited_once_with(user_id, "shop.myshopify.com")
        svc._get_shopify_integration.assert_awaited_once_with(user_id, "shop.myshopify.com", changes_plan=True)

    @pytest.mark.asyncio
    async def test_create_subscription_for_a_paid_tier(self):
        svc = _service(integration=None)
        user_id = uuid4()

        response = await svc.create_subscription("starter", user_id=user_id, shop_domain="shop.myshopify.com")

        assert response.success is False
        svc._get_shopify_integration.assert_awaited_once_with(user_id, "shop.myshopify.com", changes_plan=True)
        svc.shopify._graphql.assert_not_awaited()


class TestAnIntegrationPutInErrorMeanwhile:
    """R7-D review follow-up: the lookup raises BillingReconnectRequiredError for an integration in ERROR."""

    @pytest.mark.asyncio
    async def test_cancel_after_the_subscription_was_read_asks_to_reconnect_and_cancels_nothing(self):
        """The integration went to ERROR between reading the subscription and cancelling it (the health poll, say)."""
        svc = ShopifyBillingService(session=AsyncMock())
        svc.shopify = MagicMock()
        svc.shopify._graphql = AsyncMock(side_effect=AssertionError("no Shopify call is expected"))
        svc._read_subscription_status = create_autospec(
            svc._read_subscription_status, return_value=(ACTIVE_SUBSCRIPTION, None)
        )
        svc._get_shopify_integration = create_autospec(
            svc._get_shopify_integration,
            side_effect=BillingReconnectRequiredError(SimpleNamespace(id=uuid4(), store_url="shop.myshopify.com")),
        )
        svc._downgrade_local_subscription = create_autospec(svc._downgrade_local_subscription)

        response = await svc.cancel_subscription(user_id=uuid4(), shop_domain="shop.myshopify.com")

        assert (response.success, response.message) == (False, ShopifyBillingService.RECONNECT_REQUIRED_MESSAGE)
        svc._downgrade_local_subscription.assert_not_awaited()
        svc.shopify._graphql.assert_not_awaited()
