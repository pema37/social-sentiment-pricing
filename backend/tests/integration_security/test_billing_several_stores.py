# backend/tests/integration_security/test_billing_several_stores.py
"""
One account, two Shopify stores, one plan that Shopify bills on one of them (BUG-825, 2026-12-23).

A change that named no store took any ACTIVE one. A change to Free there answered "Downgraded to
free tier." while Shopify went on billing the other store. The billing page names the store it is
opened in, and reached the same end from the store that does not pay: "Start for Free".
A cancellation in one store ended the plan the other one pays for.

Now a change that names no store asks which one is meant, and in a store that does not pay for
the plan it stays as it is. Everything first-party is real (see conftest.py); each store has a
fake Shopify behind the network.
"""

import importlib
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

pytestmark = pytest.mark.timeout(300)

BILLING = "/api/v1/integrations/shopify/billing"
PAYS = "merchant-main.myshopify.com"
OTHER = "merchant-outlet.myshopify.com"
PLAN_CHARGE = "gid://shopify/AppSubscription/111"
OTHER_CHARGE = "gid://shopify/AppSubscription/222"

NAME_THE_STORE = (
    "Several Shopify stores are connected, so nothing was changed. Open ActualPrice in the Shopify admin "
    "of the store you mean, then try again (API requests name it as shop_domain)."
)
PAID_BY_ANOTHER_STORE = (
    "Your plan is paid through another of your Shopify stores, so it was not changed. "
    "To change it, open ActualPrice in the Shopify admin of that store. "
    "If you have uninstalled ActualPrice there, delete that store under Settings → Integrations first."
)
CANCELLED_HERE_ONLY = (
    "The subscription of this store was cancelled. Your plan is unchanged: "
    "it is paid through another of your Shopify stores."
)
UNREADABLE = "Could not check your Shopify subscription right now, so your plan was not changed. Please try again."
CANCEL_FAILED = (
    "Could not cancel your subscription with Shopify right now, so your plan was not changed. Please try again."
)

PROFESSIONAL = ("professional", PLAN_CHARGE)
FREE = ("free", None)

# Every request that changes a plan, as (route, body without a shop).
CHANGES = [
    ("subscribe", {"tier": "starter"}),
    ("subscribe", {"tier": "free"}),
    ("change-plan", {"new_tier": "professional"}),
    ("change-plan", {"new_tier": "free"}),
    ("cancel", {}),
]
TO_FREE = [("subscribe", {"tier": "free"}), ("change-plan", {"new_tier": "free"})]


class FakeShopify:
    """One shop's side of the billing API: the app's charges there by id, and what it was asked."""

    def __init__(self, charges: dict[str, str]):
        self.charges = charges
        self.asked: list[str] = []
        self.does_not_know = None  # an answer in place of the one to "do you know this charge?"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        query, variables = body["query"], body.get("variables") or {}
        if "appSubscriptionCancel" in query:
            self.asked.append("cancel")
            self.charges[variables["id"]] = "CANCELLED"
            data = {
                "appSubscriptionCancel": {
                    "userErrors": [],
                    "appSubscription": {"id": variables["id"], "status": "CANCELLED"},
                }
            }
        elif "appSubscriptionCreate" in query:
            self.asked.append("create")
            data = {
                "appSubscriptionCreate": {
                    "userErrors": [],
                    "appSubscription": {"id": "gid://shopify/AppSubscription/999"},
                    "confirmationUrl": "https://admin.shopify.com/confirm",
                }
            }
        elif "currentAppInstallation" in query:
            self.asked.append("active")
            active = [self.charge(gid) for gid, status in self.charges.items() if status == "ACTIVE"]
            data = {"currentAppInstallation": {"activeSubscriptions": active}}
        else:
            self.asked.append("charge")
            if self.does_not_know is not None:
                return self.does_not_know
            data = {"node": self.charge(variables["id"]) if variables["id"] in self.charges else None}
        return httpx.Response(200, json={"data": data})

    def charge(self, gid: str) -> dict:
        return {
            "id": gid,
            "name": "ActualPrice Professional",
            "status": self.charges[gid],
            "test": True,
            "trialDays": 0,
            "currentPeriodEnd": "2027-01-01T00:00:00Z",
            "lineItems": [],
        }


@pytest_asyncio.fixture
async def account(make_app, routes, network, session_factory, db, tables, user_id):
    """
    A merchant on Professional, billed as PLAN_CHARGE in the store PAYS, and the store OTHER,
    which has no charge. add() connects a store in the state asked for. Another account
    (somebody_else) has a plan of its own.
    """
    encrypt = importlib.import_module("core.encryption").encrypt_token
    somebody_else = uuid4()
    for owner, charge in ((somebody_else, "gid://shopify/AppSubscription/333"), (user_id, PLAN_CHARGE)):
        db.add(
            tables.Subscription(
                user_id=owner, tier="professional", status="active", monthly_price="99.00", shopify_charge_id=charge
            )
        )
        await db.commit()

    async def add(
        shop, status="ACTIVE", *, token=None, charges=None, scopes=("write_products",), owner=user_id, on="SHOPIFY"
    ):
        fake = FakeShopify(dict(charges or {}))
        network.answer("POST", f"https://{shop}/admin/api/2025-10/graphql.json", fake)
        db.add(
            tables.Integration(
                user_id=owner,
                platform=tables.EcommercePlatform[on],
                store_url=shop,
                status=tables.IntegrationStatus[status],
                access_token_encrypted=encrypt("shpat_a_token") if token is None else token,
                scopes=list(scopes),
            )
        )
        await db.commit()
        return fake

    async def plan():
        async with session_factory() as session:
            mine = select(tables.Subscription).where(tables.Subscription.user_id == user_id)
            row = (await session.execute(mine)).scalar_one()
            return row.tier, row.shopify_charge_id

    client = make_app(routes.shopify_billing, session=session_factory, user=SimpleNamespace(id=user_id))

    async def ask(route, body, shop=None):
        answer = await client.post(f"{BILLING}/{route}", json=body if shop is None else {**body, "shop_domain": shop})
        said = answer.json()
        return answer.status_code, said["detail"] if "detail" in said else said["message"]

    return SimpleNamespace(add=add, plan=plan, ask=ask, client=client, somebody_else=somebody_else)


class TestNoStoreIsNamed:
    @pytest.mark.parametrize(("route", "body"), CHANGES)
    @pytest.mark.parametrize("paying_store", ["ACTIVE", "ERROR", "PAUSED"])
    async def test_an_account_with_two_stores_is_asked_which_one(self, account, route, body, paying_store):
        pays = await account.add(PAYS, paying_store, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER)

        assert await account.ask(route, body) == (400, NAME_THE_STORE)
        assert (pays.asked, other.asked) == ([], [])
        assert await account.plan() == PROFESSIONAL

    @pytest.mark.parametrize(
        "second",
        [
            {"shop": OTHER, "status": "DISCONNECTED", "token": b"pending", "scopes": ()},
            {"shop": OTHER, "status": "ERROR", "token": b"pending", "scopes": ()},
            {"shop": PAYS, "status": "ERROR"},
            {"shop": OTHER, "owner": "somebody_else"},
        ],
        ids=["a-shop-name-only-typed-in", "a-refused-connection", "an-old-row-of-the-same-shop", "somebody-elses"],
    )
    async def test_an_account_with_one_store_is_not(self, account, second):
        if "owner" in second:
            second = {**second, "owner": account.somebody_else}
        await account.add(**second)
        pays = await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})

        assert (await account.ask("cancel", {}))[0] == 200
        assert "cancel" in pays.asked
        assert await account.plan() == FREE

    async def test_nor_is_a_charge_verified_in_any_of_them(self, account):
        """The other store does not know it: an approved charge was "declined"."""
        pays = await account.add(PAYS, "ERROR", charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER)

        answer = await account.client.post(f"{BILLING}/verify", json={"charge_id": "111"})

        assert (answer.status_code, answer.json()["status"], answer.json()["message"]) == (200, "error", NAME_THE_STORE)
        assert (pays.asked, other.asked) == ([], [])

    async def test_reading_the_status_still_needs_no_store(self, account):
        await account.add(PAYS, "ERROR", charges={PLAN_CHARGE: "ACTIVE"})
        await account.add(OTHER)

        answer = await account.client.get(f"{BILLING}/status")

        assert (answer.status_code, answer.json()["has_active_subscription"]) == (200, False)


class TestFreeInTheStoreThatDoesNotPay:
    """What the billing page asks when it is opened there and "Start for Free" is pressed."""

    @pytest.mark.parametrize(("route", "body"), TO_FREE)
    @pytest.mark.parametrize(
        ("paying_store", "token"),
        [
            ("ACTIVE", None),
            ("ERROR", None),
            ("PAUSED", None),
            ("DISCONNECTED", None),
            ("DISCONNECTED", b"pending"),  # a new connection was started there, and not finished
            ("ERROR", b"revoked"),  # its token was replaced by a newer one (token_manager), not uninstalled
        ],
    )
    async def test_the_plan_stays(self, account, route, body, paying_store, token):
        """A store that is only disconnected in ActualPrice keeps the app, and is billed for it."""
        pays = await account.add(PAYS, paying_store, token=token, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER)

        assert await account.ask(route, body, OTHER) == (400, PAID_BY_ANOTHER_STORE)
        assert (pays.asked, other.asked) == ([], ["active", "charge"])
        assert await account.plan() == PROFESSIONAL

    @pytest.mark.parametrize(("route", "body"), TO_FREE)
    async def test_a_subscription_of_its_own_ends(self, account, route, body):
        """The merchant paid twice. This store is billed for nothing then, and the answer says what goes on."""
        pays = await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER, charges={OTHER_CHARGE: "ACTIVE"})

        assert await account.ask(route, body, OTHER) == (200, CANCELLED_HERE_ONLY)
        assert (pays.charges, other.charges) == ({PLAN_CHARGE: "ACTIVE"}, {OTHER_CHARGE: "CANCELLED"})
        assert await account.plan() == PROFESSIONAL

    @pytest.mark.parametrize(
        "answer",
        [
            httpx.Response(200, json={"errors": [{"message": "Internal error"}]}),
            httpx.Response(200, json={"data": {}}),
            httpx.Response(403),
        ],
        ids=["an-error", "nothing-readable", "refused"],
    )
    async def test_an_answer_that_does_not_tell_changes_nothing(self, account, answer):
        await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER)
        other.does_not_know = answer

        assert await account.ask("change-plan", {"new_tier": "free"}, OTHER) == (400, UNREADABLE)
        assert await account.plan() == PROFESSIONAL


class TestFreeOnceNoStorePays:
    async def test_the_charge_was_this_stores_and_has_ended(self, account):
        """Shopify still knows it (CANCELLED, EXPIRED, DECLINED); only the plan here was not told."""
        here = await account.add(PAYS, charges={PLAN_CHARGE: "CANCELLED"})
        await account.add(OTHER)

        assert (await account.ask("change-plan", {"new_tier": "free"}, PAYS))[0] == 200
        assert here.asked == ["active", "charge"]
        assert await account.plan() == FREE

    async def test_the_app_was_uninstalled_from_the_store_that_paid(self, account):
        """Shopify ends the app's subscription with it (app/uninstalled stores "revoked")."""
        await account.add(PAYS, "DISCONNECTED", token=b"revoked")
        other = await account.add(OTHER)

        assert (await account.ask("change-plan", {"new_tier": "free"}, OTHER))[0] == 200
        assert other.asked == ["active"]
        assert await account.plan() == FREE

    @pytest.mark.parametrize("besides", ["nothing", "a WooCommerce store", "a refused connection", "somebody else's"])
    async def test_the_only_store_is_asked_nothing_more(self, account, besides):
        if besides == "a WooCommerce store":
            await account.add("https://shop.example.com", on="WOOCOMMERCE")
        elif besides == "a refused connection":
            await account.add(PAYS, "ERROR", token=b"pending", scopes=())
        elif besides == "somebody else's":
            await account.add(PAYS, owner=account.somebody_else)
        only = await account.add(OTHER)

        assert (await account.ask("change-plan", {"new_tier": "free"}, OTHER))[0] == 200
        assert only.asked == ["active"]
        assert await account.plan() == FREE


class TestInTheStoreThatPays:
    @pytest.mark.parametrize(("route", "body"), [*TO_FREE, ("cancel", {})])
    async def test_the_plan_ends_with_its_charge(self, account, route, body):
        pays = await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER)

        assert (await account.ask(route, body, PAYS))[0] == 200
        assert pays.charges == {PLAN_CHARGE: "CANCELLED"}
        assert (pays.asked.count("charge"), other.asked) == (0, [])
        assert await account.plan() == FREE


class TestCancelInAStoreWithASubscriptionOfItsOwn:
    async def test_only_that_subscription_ends(self, account):
        pays = await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER, charges={OTHER_CHARGE: "ACTIVE"})

        assert await account.ask("cancel", {}, OTHER) == (200, CANCELLED_HERE_ONLY)
        assert (pays.charges, other.charges) == ({PLAN_CHARGE: "ACTIVE"}, {OTHER_CHARGE: "CANCELLED"})
        assert await account.plan() == PROFESSIONAL

    async def test_nothing_is_cancelled_while_it_is_not_known_which_store_pays(self, account):
        await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER, charges={OTHER_CHARGE: "ACTIVE"})
        other.does_not_know = httpx.Response(200, json={"errors": [{"message": "Internal error"}]})

        assert await account.ask("cancel", {}, OTHER) == (400, CANCEL_FAILED)
        assert other.charges == {OTHER_CHARGE: "ACTIVE"}
        assert await account.plan() == PROFESSIONAL

    async def test_the_plan_ends_when_its_charge_was_an_older_one_of_this_store(self, account):
        """A newer charge replaced it in Shopify, and nothing recorded the newer one here."""
        here = await account.add(PAYS, charges={PLAN_CHARGE: "CANCELLED", OTHER_CHARGE: "ACTIVE"})
        await account.add(OTHER)

        assert (await account.ask("cancel", {}, PAYS))[0] == 200
        assert here.charges[OTHER_CHARGE] == "CANCELLED"
        assert await account.plan() == FREE
