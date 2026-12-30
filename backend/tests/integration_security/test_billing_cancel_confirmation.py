"""
The local plan moves to Free only once Shopify reports the subscription cancelled (BUG-488).

POST /cancel, and a change to the Free plan (POST /change-plan or /subscribe with tier
"free"), send appSubscriptionCancel for the merchant's active subscription. The service then
moved the merchant to Free whenever the answer had no userErrors: also when it returned no
subscription (appSubscription null) or one that is not CANCELLED. Shopify's reference for
the mutation (Admin API 2026-01) says to "Read the returned `appSubscription` to confirm
that its `status` is `CANCELLED`"; an ACTIVE subscription "is billed to the shop". So the
merchant could be on Free here while Shopify went on charging for the paid plan.

Now only a CANCELLED subscription in the answer moves the plan to Free. Any other answer is
a 400 that says the plan was not changed, and nothing changes. The change to Free no longer
reports that it is done when the cancellation it sent failed, nor downgrades when
it could not read the merchant's subscriptions from Shopify (an error, or an answer without
the list): an error is no proof that there is nothing to cancel.

One merchant on Professional, a real database (SQLite), the real routes and service, and a
fake Shopify behind the network mock (conftest.py here).
"""

import importlib
import json
import logging
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

BILLING = "/api/v1/integrations/shopify/billing"

SHOP = "merchant-store.myshopify.com"
TOKEN = "shpat_the_merchants_access_token"
SUBSCRIPTION = "gid://shopify/AppSubscription/4321"

NOT_CONFIRMED = (
    "Shopify did not confirm that the subscription was cancelled, so your plan was not changed. Please try again."
)
UNREADABLE = "Could not check your Shopify subscription right now, so your plan was not changed. Please try again."


def graphql_url(shop: str) -> str:
    return f"https://{shop}/admin/api/2025-10/graphql.json"


def cancel_answer(status="CANCELLED", **changes) -> dict:
    """An appSubscriptionCancel payload; status=None leaves the status out."""
    subscription = {"id": SUBSCRIPTION} if status is None else {"id": SUBSCRIPTION, "status": status}
    return {"userErrors": [], "appSubscription": subscription, **changes}


class FakeShopify:
    """The shop's Admin GraphQL API for the billing operations; remembers what it was asked."""

    def __init__(self):
        self.active = [
            {
                "id": SUBSCRIPTION,
                "name": "ActualPrice Professional",
                "status": "ACTIVE",
                "test": True,
                "trialDays": 14,
                "currentPeriodEnd": "2027-01-14T00:00:00Z",
                "lineItems": [],
            }
        ]
        self.status_body: dict | None = None  # the whole answer to the status query, if set
        self.cancel_payload: dict | None = cancel_answer()
        self.create_payload: dict | None = None
        self.operations: list[str] = []
        self.cancelled: list[dict] = []
        self.tokens: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.tokens.add(request.headers["X-Shopify-Access-Token"])
        body = json.loads(request.content)
        query, variables = body["query"], body.get("variables") or {}
        if "appSubscriptionCancel" in query:
            self.operations.append("cancel")
            self.cancelled.append(variables)
            return httpx.Response(200, json={"data": {"appSubscriptionCancel": self.cancel_payload}})
        if "appSubscriptionCreate" in query:
            self.operations.append("create")
            return httpx.Response(200, json={"data": {"appSubscriptionCreate": self.create_payload}})
        if "currentAppInstallation" in query:
            self.operations.append("status")
            if self.status_body is not None:
                return httpx.Response(200, json=self.status_body)
            return httpx.Response(200, json={"data": {"currentAppInstallation": {"activeSubscriptions": self.active}}})
        if "node(id: $id)" in query:  # the plan's charge, when it is not the active one: this shop's, ended
            self.operations.append("charge")
            return httpx.Response(200, json={"data": {"node": {"id": variables["id"], "status": "CANCELLED"}}})
        raise AssertionError(f"unexpected query: {query[:80]}")


@pytest.fixture
async def world(make_app, routes, network, session_factory, db, tables):
    """A merchant on Professional, with an ACTIVE Shopify integration and the charge Shopify bills."""
    encrypt = importlib.import_module("core.encryption").encrypt_token
    merchant = uuid4()
    rows = SimpleNamespace(
        integration=tables.Integration(
            user_id=merchant,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url=SHOP,
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=encrypt(TOKEN),
        ),
        subscription=tables.Subscription(
            user_id=merchant,
            tier="professional",
            status="active",
            monthly_price="99.00",
            shopify_charge_id=SUBSCRIPTION,
            shopify_plan_name="ActualPrice Professional",
        ),
    )
    db.add_all(vars(rows).values())
    await db.commit()
    shopify = FakeShopify()
    network.answer("POST", graphql_url(SHOP), shopify)

    async def plan():
        await db.refresh(rows.subscription)
        await db.refresh(rows.integration)
        subscription = rows.subscription
        return (subscription.tier, subscription.status, str(subscription.monthly_price), subscription.shopify_charge_id)

    return SimpleNamespace(
        shopify=shopify,
        network=network,
        plan=plan,
        integration=rows.integration,
        as_merchant=make_app(routes.shopify_billing, session=session_factory, user=SimpleNamespace(id=merchant)),
    )


UNCHANGED = ("professional", "active", "99.00", SUBSCRIPTION)


def is_free(plan) -> bool:
    tier, _status, price, charge = plan
    return (tier, price, charge) == ("free", "0.00", None)


# Answers to appSubscriptionCancel without userErrors that do not say the charge stopped.
NOT_CANCELLED = {
    "still-active": cancel_answer("ACTIVE"),
    "pending": cancel_answer("PENDING"),
    "frozen": cancel_answer("FROZEN"),
    "no-status": cancel_answer(None),
    "no-subscription": {"userErrors": [], "appSubscription": None},
    "no-user-errors-field-either": {"appSubscription": None},
    "no-payload": None,
}


class TestCancel:
    async def test_a_cancelled_subscription_moves_the_plan_to_free(self, world):
        response = await world.as_merchant.post(f"{BILLING}/cancel", json={"prorate": False})

        assert response.status_code == 200, response.text
        assert response.json() == {
            "success": True,
            "message": "Subscription cancelled successfully.",
            "status": "cancelled",
        }
        assert world.shopify.operations == ["status", "cancel"]
        assert world.shopify.cancelled == [{"id": SUBSCRIPTION, "prorate": False}]
        assert world.shopify.tokens == {TOKEN}
        assert is_free(await world.plan())

    @pytest.mark.parametrize("payload", NOT_CANCELLED.values(), ids=NOT_CANCELLED.keys())
    async def test_any_other_answer_changes_nothing(self, world, payload):
        world.shopify.cancel_payload = payload

        response = await world.as_merchant.post(f"{BILLING}/cancel", json={})

        assert (response.status_code, response.json()) == (400, {"detail": NOT_CONFIRMED})
        assert world.shopify.operations == ["status", "cancel"]
        assert await world.plan() == UNCHANGED

    async def test_user_errors_change_nothing(self, world):
        world.shopify.cancel_payload = {
            "userErrors": [{"field": ["id"], "message": "Subscription is not active"}],
            "appSubscription": None,
        }

        response = await world.as_merchant.post(f"{BILLING}/cancel", json={})

        assert (response.status_code, response.json()) == (400, {"detail": "Shopify error: Subscription is not active"})
        assert await world.plan() == UNCHANGED

    async def test_the_log_says_what_shopify_answered_and_nothing_secret(self, world, caplog):
        caplog.set_level(logging.INFO)
        world.shopify.cancel_payload = cancel_answer("ACTIVE")

        await world.as_merchant.post(f"{BILLING}/cancel", json={})

        logged = [record.getMessage() for record in caplog.records if record.name.endswith("shopify_billing")]
        assert any(f"for {SHOP}" in line and "(status: ACTIVE)" in line for line in logged), logged
        assert all(TOKEN not in record.getMessage() for record in caplog.records)

    async def test_a_status_that_is_not_shopifys_is_not_repeated_in_the_log(self, world, caplog):
        caplog.set_level(logging.WARNING)
        world.shopify.cancel_payload = cancel_answer("CANCELLED\nforged log line")

        response = await world.as_merchant.post(f"{BILLING}/cancel", json={})

        assert response.status_code == 400
        assert await world.plan() == UNCHANGED
        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert "forged" not in logged
        assert "(status: none or unknown)" in logged


@pytest.mark.parametrize(("route", "field"), [("subscribe", "tier"), ("change-plan", "new_tier")])
class TestChangeToFree:
    async def test_with_the_subscription_cancelled_the_plan_is_free(self, world, route, field):
        response = await world.as_merchant.post(f"{BILLING}/{route}", json={field: "free"})

        assert response.status_code == 200, response.text
        assert (response.json()["success"], response.json()["message"]) == (True, "Your plan is Free now.")
        assert world.shopify.operations == ["status", "status", "cancel"]
        assert world.shopify.cancelled == [{"id": SUBSCRIPTION, "prorate": True}]
        assert is_free(await world.plan())

    @pytest.mark.parametrize("payload", NOT_CANCELLED.values(), ids=NOT_CANCELLED.keys())
    async def test_a_cancellation_shopify_does_not_confirm_changes_nothing(self, world, route, field, payload):
        world.shopify.cancel_payload = payload

        response = await world.as_merchant.post(f"{BILLING}/{route}", json={field: "free"})

        assert (response.status_code, response.json()) == (400, {"detail": NOT_CONFIRMED})
        assert await world.plan() == UNCHANGED

    async def test_a_cancellation_that_failed_changes_nothing(self, world, route, field):
        world.shopify.cancel_payload = {"userErrors": [{"field": ["id"], "message": "Try again later"}]}

        response = await world.as_merchant.post(f"{BILLING}/{route}", json={field: "free"})

        assert (response.status_code, response.json()) == (400, {"detail": "Shopify error: Try again later"})
        assert await world.plan() == UNCHANGED

    @pytest.mark.parametrize(
        "body",
        [
            {"errors": [{"message": "Internal error. Looks like something went wrong on our end."}]},
            {"data": {"currentAppInstallation": None}},
            {"data": {"currentAppInstallation": {}}},
            {"data": {"currentAppInstallation": {"activeSubscriptions": None}}},
        ],
        ids=["errors", "no-installation", "no-list", "null-list"],
    )
    async def test_when_the_subscriptions_cannot_be_read_nothing_changes(self, world, route, field, body):
        world.shopify.status_body = body

        response = await world.as_merchant.post(f"{BILLING}/{route}", json={field: "free"})

        assert (response.status_code, response.json()) == (400, {"detail": UNREADABLE})
        assert world.shopify.operations == ["status"]  # nothing was cancelled
        assert await world.plan() == UNCHANGED

    async def test_without_a_subscription_at_shopify_it_is_a_local_change(self, world, route, field):
        """Positive control: Shopify read, the plan's charge has ended there, so there is nothing to cancel."""
        world.shopify.active = []

        response = await world.as_merchant.post(f"{BILLING}/{route}", json={field: "free"})

        assert response.status_code == 200, response.text
        assert response.json()["message"] == "Your plan is Free now."
        assert world.shopify.operations == ["status", "charge"]
        assert is_free(await world.plan())


class TestStatusRoute:
    async def test_an_unreadable_answer_is_still_no_active_subscription(self, world):
        """GET /status keeps its answer for an error: it changes nothing."""
        world.shopify.status_body = {"errors": [{"message": "Internal error"}]}

        response = await world.as_merchant.get(f"{BILLING}/status")

        assert response.status_code == 200, response.text
        assert response.json()["has_active_subscription"] is False
        assert await world.plan() == UNCHANGED


class TestCreateSubscription:
    async def test_a_null_payload_is_refused_with_a_message_not_a_python_error(self, world):
        """appSubscriptionCreate answered null: the AttributeError's text was the answer."""
        world.shopify.create_payload = None

        response = await world.as_merchant.post(f"{BILLING}/subscribe", json={"tier": "starter"})

        assert (response.status_code, response.json()) == (
            400,
            {"detail": "No confirmation URL returned from Shopify."},
        )
        assert world.shopify.operations == ["create"]
        await world.plan()
        assert world.integration.settings == {}  # no pending subscription stored
