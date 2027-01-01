"""
The Shopify billing routes act on the caller's own shop and on no other.

ShopifyBillingService looked an integration up by the `shop_domain` the request named,
with no owner condition, before it looked at who was asking. Every billing route is
behind a login, and registration is open, so any signed-in user who knew a merchant's
myshopify.com name could read that merchant's plan (GET /status), cancel their
subscription (POST /cancel, or tier=free on /subscribe and /change-plan), start a new
charge on their shop and write to their integration (POST /subscribe), and re-run the
activation of their local subscription (POST /verify): each time with the other
merchant's access token.

Two merchants, a real database (SQLite), the real routes and service, and a fake
Shopify behind an httpx.MockTransport. "Mallory" is the signed-in caller; "Victor" owns
victor-store.myshopify.com.
"""

import importlib
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlmodel import select

BILLING = "/api/v1/integrations/shopify/billing"

VICTOR_SHOP = "victor-store.myshopify.com"
VICTOR_TOKEN = "shpat_victors_access_token"
MALLORY_SHOP = "mallory-store.myshopify.com"
MALLORY_TOKEN = "shpat_mallorys_access_token"
VICTOR_SUBSCRIPTION = "gid://shopify/AppSubscription/111"
MALLORY_SUBSCRIPTION = "gid://shopify/AppSubscription/222"
NO_INTEGRATION = {"detail": "No active Shopify integration found. Please install the app first."}


def graphql_url(shop: str) -> str:
    return f"https://{shop}/admin/api/2025-10/graphql.json"


class FakeShopify:
    """Answers the four billing operations for one shop, and remembers what it was asked to do."""

    def __init__(self, shop: str, subscription_id: str, plan: str = "ActualPrice Professional"):
        self.shop, self.subscription_id, self.plan = shop, subscription_id, plan
        self.operations: list[str] = []
        self.tokens: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.tokens.add(request.headers["X-Shopify-Access-Token"])
        query = json.loads(request.content)["query"]
        subscription = {
            "id": self.subscription_id,
            "name": self.plan,
            "status": "ACTIVE",
            "test": True,
            "trialDays": 14,
            "currentPeriodEnd": "2027-01-01T00:00:00Z",
            "lineItems": [],
        }
        if "appSubscriptionCancel" in query:
            self.operations.append("cancel")
            data = {
                "appSubscriptionCancel": {
                    "userErrors": [],
                    "appSubscription": {"id": self.subscription_id, "status": "CANCELLED"},
                }
            }
        elif "appSubscriptionCreate" in query:
            self.operations.append("create")
            data = {
                "appSubscriptionCreate": {
                    "userErrors": [],
                    "appSubscription": {"id": "gid://shopify/AppSubscription/999"},
                    "confirmationUrl": f"https://{self.shop}/admin/charges/999/confirm",
                }
            }
        elif "currentAppInstallation" in query:
            self.operations.append("status")
            data = {"currentAppInstallation": {"activeSubscriptions": [subscription]}}
        else:
            self.operations.append("check")
            data = {"node": subscription}
        return httpx.Response(200, json={"data": data})


@pytest.fixture
async def world(make_app, routes, network, session_factory, db, tables):
    """Victor and Mallory, each with an active Shopify integration and a paid local subscription."""
    encrypt = importlib.import_module("core.encryption").encrypt_token
    victor, mallory = uuid4(), uuid4()

    def integration(owner, shop, token):
        return tables.Integration(
            user_id=owner,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url=shop,
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=encrypt(token),
        )

    def subscription(owner, charge):
        return tables.Subscription(
            user_id=owner, tier="professional", status="active", monthly_price="99.00", shopify_charge_id=charge
        )

    rows = SimpleNamespace(
        victor_integration=integration(victor, VICTOR_SHOP, VICTOR_TOKEN),
        mallory_integration=integration(mallory, MALLORY_SHOP, MALLORY_TOKEN),
        victor_subscription=subscription(victor, VICTOR_SUBSCRIPTION),
        mallory_subscription=subscription(mallory, MALLORY_SUBSCRIPTION),
    )
    db.add_all(vars(rows).values())
    await db.commit()

    victor_shopify = FakeShopify(VICTOR_SHOP, VICTOR_SUBSCRIPTION)
    mallory_shopify = FakeShopify(MALLORY_SHOP, MALLORY_SUBSCRIPTION)
    network.answer("POST", graphql_url(VICTOR_SHOP), victor_shopify)
    network.answer("POST", graphql_url(MALLORY_SHOP), mallory_shopify)

    async def reload():
        for row in vars(rows).values():
            await db.refresh(row)

    return SimpleNamespace(
        victor=victor,
        mallory=mallory,
        victor_shopify=victor_shopify,
        mallory_shopify=mallory_shopify,
        network=network,
        reload=reload,
        as_mallory=make_app(routes.shopify_billing, session=session_factory, user=SimpleNamespace(id=mallory)),
        as_victor=make_app(routes.shopify_billing, session=session_factory, user=SimpleNamespace(id=victor)),
        anonymous=make_app(routes.shopify_billing, session=session_factory),
        **vars(rows),
    )


def assert_victor_was_left_alone(world):
    """Nothing was asked of Victor's shop, and his access token was not used anywhere."""
    assert world.victor_shopify.operations == []
    assert VICTOR_TOKEN not in world.mallory_shopify.tokens
    assert all(request.url.host != VICTOR_SHOP for request in world.network.requests)


# How Mallory might name Victor's shop. Only the first spelling matched the old lookup; the
# others must not start to match now that shop domains are compared in their normal form.
VICTORS_SHOP_AS_NAMED = [VICTOR_SHOP, f"https://{VICTOR_SHOP}", "Victor-Store.MyShopify.com", "victor-store"]


@pytest.mark.parametrize("named", VICTORS_SHOP_AS_NAMED)
class TestAnotherMerchantsShop:
    async def test_status_does_not_show_the_other_merchants_plan(self, world, named):
        response = await world.as_mallory.get(f"{BILLING}/status", params={"shop_domain": named})

        assert response.status_code == 200, response.text
        assert response.json()["has_active_subscription"] is False
        assert response.json()["shopify_subscription_id"] is None
        assert_victor_was_left_alone(world)
        assert world.network.requests == []  # and Mallory's own shop was not used in its place

    async def test_cancel_does_not_cancel_the_other_merchants_subscription(self, world, named):
        response = await world.as_mallory.post(f"{BILLING}/cancel", json={"shop_domain": named})

        assert response.status_code == 400
        assert_victor_was_left_alone(world)
        assert world.network.requests == []
        await world.reload()
        assert (world.victor_subscription.tier, world.victor_subscription.shopify_charge_id) == (
            "professional",
            VICTOR_SUBSCRIPTION,
        )
        assert world.mallory_subscription.tier == "professional"  # nor her own, by accident

    @pytest.mark.parametrize("route", ["subscribe", "change-plan"])
    async def test_subscribe_and_change_plan_do_not_start_a_charge_on_the_other_shop(self, world, named, route):
        tier_field = "tier" if route == "subscribe" else "new_tier"

        response = await world.as_mallory.post(f"{BILLING}/{route}", json={tier_field: "starter", "shop_domain": named})

        assert (response.status_code, response.json()) == (400, NO_INTEGRATION)
        assert_victor_was_left_alone(world)
        assert world.network.requests == []
        await world.reload()
        assert world.victor_integration.settings == {}

    @pytest.mark.parametrize("route", ["subscribe", "change-plan"])
    async def test_downgrade_to_free_does_not_downgrade_the_other_merchant(self, world, named, route):
        tier_field = "tier" if route == "subscribe" else "new_tier"

        response = await world.as_mallory.post(f"{BILLING}/{route}", json={tier_field: "free", "shop_domain": named})

        assert (response.status_code, response.json()) == (400, NO_INTEGRATION)
        assert_victor_was_left_alone(world)
        await world.reload()
        assert (world.victor_subscription.tier, world.mallory_subscription.tier) == ("professional", "professional")

    async def test_verify_does_not_touch_the_other_merchants_subscription(self, world, named):
        response = await world.as_mallory.post(f"{BILLING}/verify", json={"charge_id": "111", "shop_domain": named})

        assert response.status_code == 200, response.text
        assert response.json()["success"] is False
        assert_victor_was_left_alone(world)
        assert world.network.requests == []
        await world.reload()
        assert world.victor_subscription.shopify_charge_id == VICTOR_SUBSCRIPTION


class TestCallerWithoutAnIntegration:
    """A fresh account, as anyone can register: naming a shop gets it nothing."""

    @pytest.fixture
    def as_newcomer(self, world, make_app, routes, session_factory):
        return make_app(routes.shopify_billing, session=session_factory, user=SimpleNamespace(id=uuid4()))

    async def test_every_route(self, world, as_newcomer):
        status = await as_newcomer.get(f"{BILLING}/status", params={"shop_domain": VICTOR_SHOP})
        cancel = await as_newcomer.post(f"{BILLING}/cancel", json={"shop_domain": VICTOR_SHOP})
        subscribe = await as_newcomer.post(f"{BILLING}/subscribe", json={"tier": "free", "shop_domain": VICTOR_SHOP})
        change = await as_newcomer.post(
            f"{BILLING}/change-plan", json={"new_tier": "starter", "shop_domain": VICTOR_SHOP}
        )
        verify = await as_newcomer.post(f"{BILLING}/verify", json={"charge_id": "111", "shop_domain": VICTOR_SHOP})

        assert status.json()["has_active_subscription"] is False
        assert (cancel.status_code, subscribe.status_code, change.status_code) == (400, 400, 400)
        assert verify.json()["success"] is False
        assert world.network.requests == []
        await world.reload()
        assert (world.victor_subscription.tier, world.victor_integration.settings) == ("professional", {})


class TestAnIntegrationInErrorIsOnlyEverTheCallersOwn:
    """
    R7-D review follow-up: the caller's own integration in ERROR now answers "reconnect your
    store" instead of "not connected" (test_billing_cannot_check.py). Another merchant's
    integration in ERROR tells Mallory nothing: naming that shop gets her the answers for a
    shop that is not hers, exactly as while it was ACTIVE. Nor is her own integration in ERROR
    taken for another shop she names.
    """

    @staticmethod
    async def put_in_error(db, tables, integration):
        integration.status = tables.IntegrationStatus.ERROR
        integration.error_message = "Stored credentials are invalid. Please reconnect."
        db.add(integration)
        await db.commit()

    @staticmethod
    async def every_route(client, named):
        return SimpleNamespace(
            status=await client.get(f"{BILLING}/status", params={"shop_domain": named}),
            subscribe=await client.post(f"{BILLING}/subscribe", json={"tier": "starter", "shop_domain": named}),
            free=await client.post(f"{BILLING}/change-plan", json={"new_tier": "free", "shop_domain": named}),
            cancel=await client.post(f"{BILLING}/cancel", json={"shop_domain": named}),
            verify=await client.post(f"{BILLING}/verify", json={"charge_id": "111", "shop_domain": named}),
        )

    @staticmethod
    def assert_answered_as_not_her_shop(answers):
        assert (answers.status.status_code, answers.status.json()["has_active_subscription"]) == (200, False)
        assert (answers.subscribe.status_code, answers.subscribe.json()) == (400, NO_INTEGRATION)
        assert (answers.free.status_code, answers.free.json()) == (400, NO_INTEGRATION)
        assert (answers.cancel.status_code, answers.cancel.json()) == (
            400,
            {"detail": "No active Shopify subscription to cancel."},
        )
        assert (answers.verify.status_code, answers.verify.json()["status"]) == (200, "declined")

    @pytest.mark.parametrize("named", VICTORS_SHOP_AS_NAMED)
    async def test_the_other_merchants_integration_in_error_reveals_nothing(self, world, db, tables, named):
        await self.put_in_error(db, tables, world.victor_integration)

        answers = await self.every_route(world.as_mallory, named)

        self.assert_answered_as_not_her_shop(answers)
        assert_victor_was_left_alone(world)
        assert world.network.requests == []

    async def test_the_callers_own_integration_in_error_is_not_taken_for_another_shop(self, world, db, tables):
        await self.put_in_error(db, tables, world.mallory_integration)

        answers = await self.every_route(world.as_mallory, VICTOR_SHOP)

        self.assert_answered_as_not_her_shop(answers)
        assert world.network.requests == []


class TestTheCallersOwnShop:
    """Positive control: the routes still work for the merchant, with their own token, on their own shop."""

    @pytest.mark.parametrize(
        "named", [None, MALLORY_SHOP, f"https://{MALLORY_SHOP}/", "Mallory-Store.MyShopify.com", "mallory-store"]
    )
    async def test_status(self, world, named):
        params = {} if named is None else {"shop_domain": named}

        response = await world.as_mallory.get(f"{BILLING}/status", params=params)

        assert response.status_code == 200, response.text
        assert response.json()["shopify_subscription_id"] == MALLORY_SUBSCRIPTION
        assert (world.mallory_shopify.operations, world.mallory_shopify.tokens) == (["status"], {MALLORY_TOKEN})
        assert world.victor_shopify.operations == []

    async def test_cancel(self, world):
        response = await world.as_mallory.post(f"{BILLING}/cancel", json={"shop_domain": MALLORY_SHOP})

        assert response.status_code == 200, response.text
        assert world.mallory_shopify.operations == ["status", "cancel"]
        await world.reload()
        assert (world.mallory_subscription.tier, world.victor_subscription.tier) == ("free", "professional")

    async def test_subscribe(self, world):
        response = await world.as_mallory.post(
            f"{BILLING}/subscribe", json={"tier": "starter", "shop_domain": MALLORY_SHOP}
        )

        assert response.status_code == 200, response.text
        assert response.json()["confirmation_url"] == f"https://{MALLORY_SHOP}/admin/charges/999/confirm"
        assert world.mallory_shopify.operations == ["create"]
        await world.reload()
        assert world.mallory_integration.settings["pending_tier"] == "starter"
        assert world.victor_integration.settings == {}

    async def test_verify_activates_the_callers_own_subscription(self, world):
        world.mallory_shopify.plan = "ActualPrice Starter"

        response = await world.as_mallory.post(
            f"{BILLING}/verify", json={"charge_id": "222", "shop_domain": MALLORY_SHOP}
        )

        assert response.status_code == 200, response.text
        assert (response.json()["success"], response.json()["tier"]) == (True, "starter")
        assert world.mallory_shopify.operations == ["check"]
        await world.reload()
        assert (world.mallory_subscription.tier, world.victor_subscription.tier) == ("starter", "professional")

    async def test_verify_without_a_shop_uses_the_callers_integration(self, world):
        response = await world.as_mallory.post(f"{BILLING}/verify", json={"charge_id": "222"})

        assert response.json()["success"] is True
        assert (world.mallory_shopify.operations, world.victor_shopify.operations) == (["check"], [])

    async def test_a_shop_name_only_chooses_among_the_callers_own_integrations(self, world, db, tables, network):
        """Mallory connects a second shop: naming it selects it; naming neither does not fall back to one of them."""
        encrypt = importlib.import_module("core.encryption").encrypt_token
        second_shop = "mallory-outlet.myshopify.com"
        db.add(
            tables.Integration(
                user_id=world.mallory,
                platform=tables.EcommercePlatform.SHOPIFY,
                store_url=f"https://{second_shop}",
                status=tables.IntegrationStatus.ACTIVE,
                access_token_encrypted=encrypt("shpat_mallorys_second_token"),
            )
        )
        await db.commit()
        second_shopify = FakeShopify(second_shop, "gid://shopify/AppSubscription/333")
        network.answer("POST", graphql_url(second_shop), second_shopify)

        second = await world.as_mallory.get(f"{BILLING}/status", params={"shop_domain": second_shop})
        neither = await world.as_mallory.get(f"{BILLING}/status", params={"shop_domain": "somebody-else.myshopify.com"})

        assert second.json()["shopify_subscription_id"] == "gid://shopify/AppSubscription/333"
        assert second_shopify.tokens == {"shpat_mallorys_second_token"}
        assert neither.json()["has_active_subscription"] is False
        assert (world.mallory_shopify.operations, world.victor_shopify.operations) == ([], [])


class TestWithoutALogin:
    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("GET", "/status?shop_domain=" + VICTOR_SHOP, None),
            ("POST", "/cancel", {"shop_domain": VICTOR_SHOP}),
            ("POST", "/subscribe", {"tier": "free", "shop_domain": VICTOR_SHOP}),
            ("POST", "/change-plan", {"new_tier": "free", "shop_domain": VICTOR_SHOP}),
            ("POST", "/verify", {"charge_id": "111", "shop_domain": VICTOR_SHOP}),
        ],
    )
    async def test_every_route_that_names_a_shop_requires_a_login(self, world, method, path, body):
        """
        There is no flow that reaches the billing service without a user: the lookup may rely on one.

        GET /callback (Shopify's returnUrl) is no longer in this list (BUG-361): it has no
        login, and the user comes from the returnUrl's signed state instead
        (test_billing_return.py). Without such a state it only forwards the browser:
        test_the_return_url_without_a_state_only_forwards below.
        """
        response = await world.anonymous.request(method, f"{BILLING}{path}", json=body)

        assert response.status_code == 401
        assert world.network.requests == []
        await world.reload()
        assert world.victor_subscription.tier == "professional"

    async def test_the_return_url_without_a_state_only_forwards(self, world):
        """
        It used to answer 401 here; now it forwards the browser and changes nothing.

        Into the shop's Shopify admin, to the app (BUG-601's return half), as every return with a
        shop; conftest.py here pins SHOPIFY_CLIENT_ID.
        """
        response = await world.anonymous.get(f"{BILLING}/callback?charge_id=111&shop=" + VICTOR_SHOP)

        assert response.status_code == 302
        assert response.headers["location"] == "https://admin.shopify.com/store/victor-store/apps/test-client-id"
        assert world.network.requests == []
        await world.reload()
        assert (world.victor_subscription.tier, world.victor_subscription.shopify_charge_id) == (
            "professional",
            VICTOR_SUBSCRIPTION,
        )

    async def test_plans_are_public(self, world):
        response = await world.anonymous.get(f"{BILLING}/plans")

        assert response.status_code == 200
        assert [plan["tier"] for plan in response.json()["plans"]] == ["free", "starter", "professional"]


class TestServiceLookup:
    """ShopifyBillingService._get_shopify_integration(): the one place an integration is chosen."""

    @pytest.fixture
    def service(self, world, db):
        module = importlib.import_module("services.integration.shopify_billing")
        return module.ShopifyBillingService(session=db)

    async def test_without_a_user_there_is_no_integration(self, service):
        assert await service._get_shopify_integration(shop_domain=VICTOR_SHOP) is None
        assert await service._get_shopify_integration() is None

    async def test_a_user_gets_only_their_own_integration(self, service, world):
        own = await service._get_shopify_integration(user_id=world.mallory)
        named_own = await service._get_shopify_integration(user_id=world.mallory, shop_domain=MALLORY_SHOP)
        named_other = await service._get_shopify_integration(user_id=world.mallory, shop_domain=VICTOR_SHOP)

        assert (own.id, named_own.id) == (world.mallory_integration.id, world.mallory_integration.id)
        assert named_other is None

    async def test_a_disconnected_integration_is_not_returned(self, service, world, db, tables):
        world.mallory_integration.status = tables.IntegrationStatus.DISCONNECTED
        db.add(world.mallory_integration)
        await db.commit()

        assert await service._get_shopify_integration(user_id=world.mallory) is None

    @pytest.mark.parametrize("named", [None, MALLORY_SHOP])
    async def test_a_paused_integration_is_returned_to_its_owner_only(self, service, world, db, tables, named):
        """A pause does not end the Shopify charge, so the plan can still be changed there (BUG-1141)."""
        world.mallory_integration.status = tables.IntegrationStatus.PAUSED
        db.add(world.mallory_integration)
        await db.commit()

        own = await service._get_shopify_integration(user_id=world.mallory, shop_domain=named)
        others = await service._get_shopify_integration(user_id=world.victor, shop_domain=MALLORY_SHOP)

        assert own.id == world.mallory_integration.id
        assert others is None

    @pytest.mark.parametrize("named", [None, MALLORY_SHOP])
    async def test_an_integration_in_error_is_not_returned_either_it_asks_for_a_reconnect(
        self, service, world, db, tables, named
    ):
        """
        R7-D review follow-up: this returned None, as for no integration, so every billing route
        answered as if the shop were not connected ("declined", "install the app first",
        "nothing to cancel"). ERROR is the state the app puts a store whose token cannot be
        used into: the lookup raises BillingReconnectRequiredError, carrying neither the token
        nor the integration's error message, and still returns nothing to use.
        """
        world.mallory_integration.status = tables.IntegrationStatus.ERROR
        world.mallory_integration.error_message = "Stored credentials are invalid. Please reconnect."
        db.add(world.mallory_integration)
        await db.commit()
        billing = importlib.import_module("services.integration.shopify_billing")

        with pytest.raises(billing.BillingReconnectRequiredError) as raised:
            await service._get_shopify_integration(user_id=world.mallory, shop_domain=named)

        assert (raised.value.store_url, raised.value.integration_id) == (
            MALLORY_SHOP,
            str(world.mallory_integration.id),
        )
        assert MALLORY_TOKEN not in str(raised.value) and "Stored credentials" not in str(raised.value)
        assert world.network.requests == []

    async def test_a_woocommerce_integration_is_not_a_shopify_one(self, service, world, db, tables):
        other_user = uuid4()
        db.add(
            tables.Integration(
                user_id=other_user,
                platform=tables.EcommercePlatform.WOOCOMMERCE,
                store_url=VICTOR_SHOP,
                status=tables.IntegrationStatus.ACTIVE,
                access_token_encrypted=b"x",
            )
        )
        await db.commit()

        assert await service._get_shopify_integration(user_id=other_user, shop_domain=VICTOR_SHOP) is None

    async def test_verify_subscription_needs_the_user(self, service, world):
        assert await service.verify_subscription("111", VICTOR_SHOP) == (False, None, None)
        assert await service.verify_subscription("111", VICTOR_SHOP, user_id=world.mallory) == (False, None, None)
        assert world.network.requests == []

        active, tier, gid = await service.verify_subscription("111", VICTOR_SHOP, user_id=world.victor)

        assert (active, tier, gid) == (True, "professional", VICTOR_SUBSCRIPTION)
        assert world.victor_shopify.tokens == {VICTOR_TOKEN}

    async def test_rows_of_this_test_are_what_the_database_holds(self, world, db, tables):
        """Guards the fixture: two integrations, two owners."""
        owners = {row.user_id for row in (await db.execute(select(tables.Integration))).scalars().all()}

        assert owners == {world.victor, world.mallory}
