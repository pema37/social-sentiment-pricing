# backend/tests/integration_security/test_billing_several_stores.py
"""
One account, two Shopify stores, one plan that Shopify bills on one of them (BUG-825, 2026-12-23;
BUG-980 and BUG-986, 2026-12-29).

A change that named no store took any ACTIVE one. A change to Free there answered "Downgraded to
free tier." while Shopify went on billing the other store. The billing page names the store it is
opened in, and reached the same end from the store that does not pay: "Start for Free".
A cancellation in one store ended the plan the other one pays for.

Now a change that names no store asks which one is meant, and in a store that does not pay for
the plan it stays as it is.

That plan covers every store of the account. Opened in the store that does not pay, the billing page
said "No active subscription", and a paid plan chosen there was a second charge (BUG-980): it is
refused now, and GET /status says which store pays. When the store that paid had been deleted here,
a change to Free or a cancellation did not say that Shopify may go on billing it (BUG-986): the
answer does now, and GET /status tells that no connected store pays.

It also tells of a plan that is not paid through Shopify, but with MNEE (BUG-1114, 2026-12-30).

Everything first-party is real (see conftest.py); each store has a fake Shopify behind the network.
"""

import asyncio
import importlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

pytestmark = pytest.mark.timeout(300)

BILLING = "/api/v1/integrations/shopify/billing"
PAYS = "merchant-main.myshopify.com"
OTHER = "merchant-outlet.myshopify.com"
THIRD = "merchant-third.myshopify.com"
PLAN_CHARGE = "gid://shopify/AppSubscription/111"
OTHER_CHARGE = "gid://shopify/AppSubscription/222"

NAME_THE_STORE = (
    "Several Shopify stores are connected, so nothing was changed. Open ActualPrice in the Shopify admin "
    "of the store you mean, then try again (API requests name it as shop_domain)."
)
PAID_BY_ANOTHER_STORE = (
    "Your plan is paid through another of your Shopify stores, so it was not changed. "
    "To change it, open ActualPrice in the Shopify admin of that store. "
    "If you have uninstalled ActualPrice there, delete that store under Integrations first."
)
CANCELLED_HERE_ONLY = (
    "The subscription of this store was cancelled. Your plan is unchanged: "
    "it is paid through another of your Shopify stores."
)
CANCELLED_NOT_THE_PLAN = (
    "The subscription of this store was cancelled. Your plan is unchanged: it is not paid through Shopify."
)
UNREADABLE = "Could not check your Shopify subscription right now, so your plan was not changed. Please try again."
CANCEL_FAILED = (
    "Could not cancel your subscription with Shopify right now, so your plan was not changed. Please try again."
)
CREATE_FAILED = "Could not start the subscription with Shopify right now. Please try again."
RECONNECT = (
    "ActualPrice can no longer use your Shopify store's connection, so your subscription could not be "
    "checked or changed. Reconnect your store under Integrations, then try again."
)
FREE_NOW = "Your plan is Free now."
PAID_BY_UNCONNECTED_STORE = (
    "Your plan is Free now. It was paid through a store that is no longer connected here. "
    "If ActualPrice is still installed in that store, Shopify goes on billing it. "
    "Uninstall ActualPrice there to end the charge."
)

PROFESSIONAL = ("professional", PLAN_CHARGE)
FREE = ("free", None)
NOT_SAID = (None, None, None)  # who_pays() of a status that does not say it

# Every request that changes a plan, as (route, body without a shop).
CHANGES = [
    ("subscribe", {"tier": "starter"}),
    ("subscribe", {"tier": "free"}),
    ("change-plan", {"new_tier": "professional"}),
    ("change-plan", {"new_tier": "free"}),
    ("cancel", {}),
]
TO_FREE = [("subscribe", {"tier": "free"}), ("change-plan", {"new_tier": "free"})]
TO_PAID = [("subscribe", {"tier": "starter"}), ("change-plan", {"new_tier": "professional"})]

# What a store that Shopify may still bill looks like here, as (status, token). One that is only
# disconnected in ActualPrice keeps the app.
MAY_PAY = [
    ("ACTIVE", None),
    ("ERROR", None),
    ("PAUSED", None),
    ("DISCONNECTED", None),
    ("DISCONNECTED", b"pending"),  # a new connection was started there, and not finished
    ("ERROR", b"revoked"),  # its token was replaced by a newer one (token_manager), not uninstalled
]
# Only a store in use, or a paused one, is asked whether the plan's charge is its own. The others may pay all the same.
ASKED = {"ACTIVE": ["charge"], "ERROR": [], "PAUSED": ["charge"], "DISCONNECTED": []}
# The charges of a store that does not pay for the plan.
OWN = [pytest.param({}, id="nothing-here"), pytest.param({OTHER_CHARGE: "ACTIVE"}, id="one-of-its-own")]
# Answers to "do you know this charge?" that do not tell.
DOES_NOT_TELL = [
    pytest.param(httpx.Response(200, json={"errors": [{"message": "Internal error"}]}), id="an-error"),
    pytest.param(httpx.Response(200, json={"data": {}}), id="nothing-readable"),
    pytest.param(httpx.Response(403), id="refused"),
]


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
    which has no charge. add() connects a store in the state asked for; without PAYS, it is as
    after PAYS was deleted here. Another account (somebody_else) has a plan of its own.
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

    mine = select(tables.Subscription).where(tables.Subscription.user_id == user_id)

    async def plan():
        async with session_factory() as session:
            row = (await session.execute(mine)).scalar_one()
            return row.tier, row.shopify_charge_id

    async def set_plan(tier, charge, name=None, ends=None, status="active"):
        async with session_factory() as session:
            row = (await session.execute(mine)).scalar_one()
            row.tier, row.shopify_charge_id, row.shopify_plan_name = tier, charge, name
            row.current_period_end, row.status = ends, status
            await session.commit()

    client = make_app(routes.shopify_billing, session=session_factory, user=SimpleNamespace(id=user_id))

    async def ask(route, body, shop=None):
        answer = await client.post(f"{BILLING}/{route}", json=body if shop is None else {**body, "shop_domain": shop})
        said = answer.json()
        return answer.status_code, said["detail"] if "detail" in said else said["message"]

    async def status(shop):
        answer = await client.get(f"{BILLING}/status", params={"shop_domain": shop})
        assert answer.status_code == 200, answer.text
        return answer.json()

    return SimpleNamespace(
        add=add, plan=plan, set_plan=set_plan, ask=ask, status=status, client=client, somebody_else=somebody_else
    )


def who_pays(status: dict) -> tuple:
    """What GET /status says of the account's plan when the store it was asked for does not pay for it."""
    return status["plan_paid_in"], status["paying_store"], status["account_tier"]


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
        assert who_pays(answer.json()) == ("another_store", PAYS, "professional")


class TestAPlanThatIsNotPaidThroughShopify:
    """It was paid with MNEE, and the store is billed for a subscription besides (BUG-1113)."""

    @pytest.mark.parametrize("ends", [None, datetime.now(UTC) + timedelta(days=3)], ids=["no-end", "paid-time-runs"])
    @pytest.mark.parametrize(("route", "body"), [("cancel", {}), *TO_FREE])
    async def test_it_outlives_the_subscription_of_the_store(self, account, route, body, ends):
        """It became Free: "Subscription cancelled successfully."."""
        await account.set_plan("enterprise", None, ends=ends)
        here = await account.add(PAYS, charges={OTHER_CHARGE: "ACTIVE"})

        assert await account.ask(route, body, PAYS) == (200, CANCELLED_NOT_THE_PLAN)
        assert here.charges == {OTHER_CHARGE: "CANCELLED"}
        assert await account.plan() == ("enterprise", None)

    @pytest.mark.parametrize(("route", "body"), [("cancel", {}), *TO_FREE])
    async def test_one_whose_paid_time_is_over_ends_with_it(self, account, route, body):
        """Nobody pays for it any more, and nothing else would end it (BUG-552)."""
        await account.set_plan("enterprise", None, ends=datetime.now(UTC) - timedelta(minutes=1))
        await account.add(PAYS, charges={OTHER_CHARGE: "ACTIVE"})

        assert (await account.ask(route, body, PAYS))[0] == 200
        assert await account.plan() == FREE

    @pytest.mark.parametrize(("route", "body"), TO_FREE)
    async def test_free_ends_it_in_a_store_that_is_billed_for_nothing(self, account, route, body):
        await account.set_plan("enterprise", None)
        await account.add(PAYS)

        assert await account.ask(route, body, PAYS) == (200, FREE_NOW)
        assert await account.plan() == FREE


class TestFreeInTheStoreThatDoesNotPay:
    """What the billing page asks when it is opened there and "Start for Free" is pressed."""

    @pytest.mark.parametrize(("route", "body"), TO_FREE)
    @pytest.mark.parametrize(("paying_store", "token"), MAY_PAY)
    async def test_the_plan_stays(self, account, route, body, paying_store, token):
        pays = await account.add(PAYS, paying_store, token=token, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER)

        assert await account.ask(route, body, OTHER) == (400, PAID_BY_ANOTHER_STORE)
        assert (pays.asked, other.asked) == (ASKED[paying_store], ["active", "charge"])
        assert await account.plan() == PROFESSIONAL

    @pytest.mark.parametrize(("route", "body"), TO_FREE)
    async def test_a_subscription_of_its_own_ends(self, account, route, body):
        """The merchant paid twice. This store is billed for nothing then, and the answer says what goes on."""
        pays = await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER, charges={OTHER_CHARGE: "ACTIVE"})

        assert await account.ask(route, body, OTHER) == (200, CANCELLED_HERE_ONLY)
        assert (pays.charges, other.charges) == ({PLAN_CHARGE: "ACTIVE"}, {OTHER_CHARGE: "CANCELLED"})
        assert await account.plan() == PROFESSIONAL

    @pytest.mark.parametrize("answer", DOES_NOT_TELL)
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

        assert await account.ask("change-plan", {"new_tier": "free"}, PAYS) == (200, FREE_NOW)
        assert here.asked == ["active", "charge"]
        assert await account.plan() == FREE

    async def test_the_app_was_uninstalled_from_the_store_that_paid(self, account):
        """
        Shopify ends the app's subscription with it (app/uninstalled stores "revoked"). The answer is
        the one for a deleted store, and true here too: "if ActualPrice is still installed in that store".
        """
        await account.add(PAYS, "DISCONNECTED", token=b"revoked")
        other = await account.add(OTHER)

        assert await account.ask("change-plan", {"new_tier": "free"}, OTHER) == (200, PAID_BY_UNCONNECTED_STORE)
        assert other.asked == ["active", "charge"]
        assert await account.plan() == FREE

    async def test_two_paused_stores_do_not_name_each_other(self, account):
        """The store that paid was deleted here. Neither of the two pays, and the plan can be changed (BUG-1141)."""
        first = await account.add(PAYS, "PAUSED")
        second = await account.add(OTHER, "PAUSED")

        assert await account.ask("change-plan", {"new_tier": "free"}, OTHER) == (200, PAID_BY_UNCONNECTED_STORE)
        assert (first.asked, second.asked) == (["charge"], ["active", "charge"])
        assert await account.plan() == FREE

    @pytest.mark.parametrize(("route", "body"), TO_FREE)
    @pytest.mark.parametrize("besides", ["nothing", "a WooCommerce store", "a refused connection", "somebody else's"])
    async def test_the_only_store_is_asked_whether_the_charge_was_its_own(self, account, route, body, besides):
        """
        It was not: the store that paid was deleted here. Shopify goes on billing it if it still has
        the app, and "Downgraded to free tier." did not say so (BUG-986).
        """
        if besides == "a WooCommerce store":
            await account.add("https://shop.example.com", on="WOOCOMMERCE")
        elif besides == "a refused connection":
            await account.add(PAYS, "ERROR", token=b"pending", scopes=())
        elif besides == "somebody else's":
            await account.add(PAYS, owner=account.somebody_else)
        only = await account.add(OTHER)

        assert await account.ask(route, body, OTHER) == (200, PAID_BY_UNCONNECTED_STORE)
        assert only.asked == ["active", "charge"]
        assert await account.plan() == FREE

    @pytest.mark.parametrize(("route", "body"), [*TO_FREE, ("cancel", {})])
    async def test_the_same_is_said_when_a_subscription_of_the_only_store_ends(self, account, route, body):
        only = await account.add(OTHER, charges={OTHER_CHARGE: "ACTIVE"})

        said = f"The subscription of this store was cancelled. {PAID_BY_UNCONNECTED_STORE}"
        assert await account.ask(route, body, OTHER) == (200, said)
        assert only.charges == {OTHER_CHARGE: "CANCELLED"}
        assert await account.plan() == FREE

    @pytest.mark.parametrize(
        ("route", "body", "own", "said"),
        [
            ("change-plan", {"new_tier": "free"}, {}, UNREADABLE),
            ("change-plan", {"new_tier": "free"}, {OTHER_CHARGE: "ACTIVE"}, CANCEL_FAILED),
            ("cancel", {}, {OTHER_CHARGE: "ACTIVE"}, CANCEL_FAILED),
        ],
    )
    async def test_nothing_changes_while_it_is_not_known_who_paid(self, account, route, body, own, said):
        only = await account.add(OTHER, charges=own)
        only.does_not_know = httpx.Response(403)

        assert await account.ask(route, body, OTHER) == (400, said)
        assert only.charges == own
        assert await account.plan() == PROFESSIONAL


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


class TestAPaidPlan:
    """A store that does not pay for the plan starts no charge of its own (BUG-980)."""

    @pytest.mark.parametrize(("route", "body"), TO_PAID)
    @pytest.mark.parametrize(("paying_store", "token"), MAY_PAY)
    async def test_is_refused_while_another_store_pays(self, account, route, body, paying_store, token):
        """It answered with Shopify's page to approve the second charge."""
        pays = await account.add(PAYS, paying_store, token=token, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER)

        assert await account.ask(route, body, OTHER) == (400, PAID_BY_ANOTHER_STORE)
        assert (pays.asked, other.asked) == (ASKED[paying_store], ["charge"])
        assert await account.plan() == PROFESSIONAL

    @pytest.mark.parametrize(("route", "body"), TO_PAID)
    async def test_is_refused_also_in_a_store_with_a_subscription_of_its_own(self, account, route, body):
        """The merchant pays twice already, and would go on doing so with the new one."""
        await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER, charges={OTHER_CHARGE: "ACTIVE"})

        assert await account.ask(route, body, OTHER) == (400, PAID_BY_ANOTHER_STORE)
        assert other.asked == ["charge"]

    async def test_is_refused_without_a_store_named_when_the_one_that_pays_is_disconnected(self, account):
        """The other one is the only store connected, so nothing asks which one is meant."""
        await account.add(PAYS, "DISCONNECTED", charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER)

        assert await account.ask("subscribe", {"tier": "starter"}) == (400, PAID_BY_ANOTHER_STORE)
        assert other.asked == ["charge"]

    @pytest.mark.parametrize(("route", "body"), TO_PAID)
    async def test_is_started_in_the_store_that_pays(self, account, route, body):
        """Shopify replaces that store's charge with the new one."""
        pays = await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER)

        assert (await account.ask(route, body, PAYS))[0] == 200
        assert (pays.asked, other.asked) == (["charge", "create"], [])

    @pytest.mark.parametrize(("route", "body"), TO_PAID)
    @pytest.mark.parametrize("tier", ["free", "starter"])
    async def test_is_started_in_any_store_while_shopify_bills_none(self, account, route, body, tier):
        """The first plan, or one that is not paid through Shopify: there is no charge to ask for."""
        await account.set_plan(tier, None)
        first = await account.add(PAYS)
        other = await account.add(OTHER)

        assert (await account.ask(route, body, OTHER))[0] == 200
        assert (first.asked, other.asked) == ([], ["create"])

    @pytest.mark.parametrize("uninstalled", [False, True], ids=["deleted", "uninstalled"])
    async def test_is_started_once_the_store_that_paid_is_no_longer_connected(self, account, uninstalled):
        """No other store can be the one to change the plan in, so nothing is asked."""
        if uninstalled:
            await account.add(PAYS, "DISCONNECTED", token=b"revoked")
        only = await account.add(OTHER)

        assert (await account.ask("subscribe", {"tier": "starter"}, OTHER))[0] == 200
        assert only.asked == ["create"]

    @pytest.mark.parametrize("answer", DOES_NOT_TELL)
    async def test_is_not_started_while_it_is_not_known_which_store_pays(self, account, answer):
        await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER)
        other.does_not_know = answer

        assert await account.ask("subscribe", {"tier": "starter"}, OTHER) == (400, CREATE_FAILED)
        assert other.asked == ["charge"]
        assert await account.plan() == PROFESSIONAL

    async def test_asks_for_a_reconnect_when_the_store_cannot_be_asked(self, account):
        """That question is the first to need the store's token, which cannot be read."""
        await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER, token=b"not a token that can be read")

        assert await account.ask("subscribe", {"tier": "starter"}, OTHER) == (400, RECONNECT)
        assert other.asked == []


class TestTheStatusSaysWhoPays:
    """The billing page said "No active subscription" in every store but the one that pays (BUG-980)."""

    @pytest.mark.parametrize("own", OWN)
    @pytest.mark.parametrize("third", [None, "ACTIVE", "PAUSED"])
    async def test_another_store(self, account, third, own):
        """The one that knows the charge, whichever others there are."""
        if third is not None:
            await account.add(THIRD, third)
        pays = await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER, charges=own)

        status = await account.status(OTHER)

        assert who_pays(status) == ("another_store", PAYS, "professional")
        assert status["has_active_subscription"] is bool(own)
        assert (pays.asked, other.asked) == (["charge"], ["active", "charge"])

    @pytest.mark.parametrize(
        "besides",
        [
            {"shop": THIRD, "status": "DISCONNECTED", "token": b"revoked"},
            {"shop": THIRD, "status": "ERROR", "token": b"pending", "scopes": ()},
            {"shop": f"https://{PAYS}", "status": "ERROR"},
        ],
        ids=["an-uninstalled-store", "a-refused-connection", "an-old-row-of-the-store-that-pays"],
    )
    async def test_it_is_named_when_only_that_store_can_be_billed(self, account, besides):
        await account.add(PAYS, "DISCONNECTED", charges={PLAN_CHARGE: "ACTIVE"})
        await account.add(**besides)
        await account.add(OTHER)

        assert who_pays(await account.status(OTHER)) == ("another_store", PAYS, "professional")

    @pytest.mark.parametrize("tier", ["free", "enterprise"])
    async def test_the_plan_is_the_one_the_charge_pays_for(self, account, tier):
        """Payments (MNEE) changed the plan and left its charge until BUG-1113: "Your Free plan is paid ..."."""
        await account.set_plan(tier, PLAN_CHARGE, "ActualPrice Professional")
        await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        await account.add(OTHER)

        assert who_pays(await account.status(OTHER)) == ("another_store", PAYS, "professional")

    @pytest.mark.parametrize("own", OWN)
    @pytest.mark.parametrize("uninstalled", [False, True], ids=["deleted", "uninstalled"])
    async def test_a_store_that_is_no_longer_connected(self, account, uninstalled, own):
        if uninstalled:
            await account.add(PAYS, "DISCONNECTED", token=b"revoked")
        other = await account.add(OTHER, charges=own)

        status = await account.status(OTHER)

        assert who_pays(status) == ("unconnected_store", None, "professional")
        assert status["has_active_subscription"] is bool(own)
        assert other.asked == ["active", "charge"]

    @pytest.mark.parametrize("stores", [1, 2])
    async def test_not_in_the_store_that_pays_which_is_asked_nothing_more(self, account, stores):
        pays = await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        if stores == 2:
            await account.add(OTHER)

        status = await account.status(PAYS)

        assert who_pays(status) == NOT_SAID
        assert (status["shopify_subscription_id"], pays.asked) == (PLAN_CHARGE, ["active"])

    async def test_not_when_the_charge_was_this_stores_and_has_ended(self, account):
        here = await account.add(PAYS, charges={PLAN_CHARGE: "CANCELLED"})
        await account.add(OTHER)

        assert who_pays(await account.status(PAYS)) == NOT_SAID
        assert here.asked == ["active", "charge"]

    @pytest.mark.parametrize("own", OWN)
    @pytest.mark.parametrize("ends", [None, timedelta(days=3)], ids=["no-end", "paid-time-runs"])
    async def test_a_plan_paid_with_mnee(self, account, ends, own):
        """The page said "No active subscription", and a plan begun there was paid for besides it (BUG-1114)."""
        await account.set_plan("starter", None, ends=ends and datetime.now(UTC) + ends)
        await account.add(PAYS)
        other = await account.add(OTHER, charges=own)

        status = await account.status(OTHER)

        assert who_pays(status) == ("outside_shopify", None, "starter")
        assert status["has_active_subscription"] is bool(own)
        assert other.asked == ["active"]

    async def test_the_plan_the_account_has_whatever_name_an_old_charge_left(self, account):
        await account.set_plan("enterprise", None, "ActualPrice Starter")
        await account.add(PAYS)

        assert who_pays(await account.status(PAYS)) == ("outside_shopify", None, "enterprise")

    @pytest.mark.parametrize(
        ("tier", "ends", "plan_status"),
        [("free", None, "active"), ("starter", timedelta(minutes=-1), "active"), ("starter", None, "cancelled")],
        ids=["free", "paid-time-over", "cancelled"],
    )
    async def test_not_when_nobody_pays_and_nothing_more_is_asked(self, account, tier, ends, plan_status):
        await account.set_plan(tier, None, ends=ends and datetime.now(UTC) + ends, status=plan_status)
        await account.add(PAYS)
        other = await account.add(OTHER)

        assert who_pays(await account.status(OTHER)) == NOT_SAID
        assert other.asked == ["active"]

    @pytest.mark.parametrize("answer", DOES_NOT_TELL)
    async def test_the_rest_is_answered_when_it_cannot_be_found_out(self, account, answer):
        await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER, charges={OTHER_CHARGE: "ACTIVE"})
        other.does_not_know = answer

        status = await account.status(OTHER)

        assert who_pays(status) == NOT_SAID
        assert (status["has_active_subscription"], status["shopify_subscription_id"]) == (True, OTHER_CHARGE)
        assert other.asked == ["active", "charge"]

    async def test_also_when_the_database_fails(self, account, monkeypatch):
        await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        await account.add(OTHER, charges={OTHER_CHARGE: "ACTIVE"})
        billing = importlib.import_module("services.integration.shopify_billing").ShopifyBillingService
        monkeypatch.setattr(billing, "_other_shops_still_billed", AsyncMock(side_effect=OSError("no connection")))

        status = await account.status(OTHER)

        assert who_pays(status) == NOT_SAID
        assert (status["has_active_subscription"], status["shopify_subscription_id"]) == (True, OTHER_CHARGE)

    async def test_nothing_is_asked_after_an_answer_that_was_not_read_in_full(self, account):
        await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        other = await account.add(OTHER, charges={"": "ACTIVE"})  # an active subscription without its id

        status = await account.status(OTHER)

        assert (status["has_active_subscription"], who_pays(status)) == (True, NOT_SAID)
        assert other.asked == ["active"]


class TestTheOtherStoresAreAsked:
    """
    The plan records its charge, not the store it is on. When the store that paid had been deleted
    here, each of two others that were left named the other one as the store that pays, and the plan
    could be changed in neither.
    """

    async def test_the_one_that_paid_was_deleted_and_two_are_left(self, account):
        one, another = await account.add(OTHER), await account.add(THIRD)

        assert who_pays(await account.status(OTHER)) == ("unconnected_store", None, "professional")
        assert (one.asked, another.asked) == (["active", "charge"], ["charge"])
        assert who_pays(await account.status(THIRD)) == ("unconnected_store", None, "professional")

    @pytest.mark.parametrize(("route", "body"), TO_FREE)
    async def test_then_the_plan_can_become_free(self, account, route, body):
        await account.add(OTHER)
        await account.add(THIRD)

        assert await account.ask(route, body, OTHER) == (200, PAID_BY_UNCONNECTED_STORE)
        assert await account.plan() == FREE

    @pytest.mark.parametrize(("route", "body"), TO_PAID)
    async def test_and_a_paid_plan_can_be_started(self, account, route, body):
        here, _ = await account.add(OTHER), await account.add(THIRD)

        assert (await account.ask(route, body, OTHER))[0] == 200
        assert here.asked == ["charge", "create"]

    async def test_a_cancellation_ends_the_plan_then(self, account):
        await account.add(OTHER, charges={OTHER_CHARGE: "ACTIVE"})
        await account.add(THIRD)

        said = f"The subscription of this store was cancelled. {PAID_BY_UNCONNECTED_STORE}"
        assert await account.ask("cancel", {}, OTHER) == (200, said)
        assert await account.plan() == FREE

    @pytest.mark.parametrize("ended", ["CANCELLED", "DECLINED", "EXPIRED"])
    async def test_a_charge_that_has_ended_there_pays_for_nothing(self, account, ended):
        """Only the plan here was not told."""
        await account.add(PAYS, charges={PLAN_CHARGE: ended})
        here = await account.add(OTHER)

        assert who_pays(await account.status(OTHER)) == NOT_SAID
        assert (await account.ask("subscribe", {"tier": "starter"}, OTHER))[0] == 200
        assert here.asked[-1] == "create"
        assert await account.ask("change-plan", {"new_tier": "free"}, OTHER) == (200, FREE_NOW)
        assert await account.plan() == FREE

    async def test_one_that_is_on_hold_goes_on_later(self, account):
        """Shopify paused that shop: the charge comes back with it."""
        await account.add(PAYS, charges={PLAN_CHARGE: "FROZEN"})
        await account.add(OTHER)

        assert who_pays(await account.status(OTHER)) == ("another_store", PAYS, "professional")
        assert await account.ask("subscribe", {"tier": "starter"}, OTHER) == (400, PAID_BY_ANOTHER_STORE)

    @pytest.mark.parametrize("answer", DOES_NOT_TELL)
    async def test_one_that_does_not_tell_may_be_the_one(self, account, answer):
        """The plan stays, and the store is named, because the third one said no."""
        await account.add(THIRD)
        pays = await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        pays.does_not_know = answer
        await account.add(OTHER)

        assert who_pays(await account.status(OTHER)) == ("another_store", PAYS, "professional")
        assert await account.ask("change-plan", {"new_tier": "free"}, OTHER) == (400, PAID_BY_ANOTHER_STORE)
        assert await account.plan() == PROFESSIONAL

    async def test_nobody_waits_long_for_one_that_is_busy(self, account, monkeypatch):
        """A sync has used up what Shopify lets it ask: the store's next request waits up to 30 seconds."""
        busy = await account.add(PAYS, charges={PLAN_CHARGE: "ACTIVE"})
        await account.add(OTHER)
        monkeypatch.setattr(importlib.import_module("services.integration.shopify_billing"), "OTHER_STORE_SECONDS", 0.1)
        rate_limit = importlib.import_module("services.integration.rate_limit")
        monkeypatch.setattr(rate_limit, "asyncio", asyncio)  # these tests do not wait for a limit otherwise
        await rate_limit.rate_limit_tracker.mark_rate_limited(PAYS, 25)

        assert who_pays(await account.status(OTHER)) == ("another_store", PAYS, "professional")
        assert busy.asked == []

    async def test_one_whose_token_cannot_be_read_may_be_the_one(self, account):
        pays = await account.add(PAYS, token=b"not a token that can be read", charges={PLAN_CHARGE: "ACTIVE"})
        await account.add(OTHER)

        for _ in range(2):  # the first question puts it in ERROR, as any other use of it does
            assert await account.ask("subscribe", {"tier": "starter"}, OTHER) == (400, PAID_BY_ANOTHER_STORE)
        assert pays.asked == []

    async def test_none_is_named_when_two_may_be_the_one(self, account):
        """Neither can be asked."""
        await account.add(PAYS, "ERROR", charges={PLAN_CHARGE: "ACTIVE"})
        await account.add(THIRD, "DISCONNECTED")
        await account.add(OTHER)

        assert who_pays(await account.status(OTHER)) == ("another_store", None, "professional")

    async def test_a_paused_one_that_knows_the_charge_is_named(self, account):
        """It is asked as one in use is (BUG-1141): the other one, which cannot be asked, is out of the question then."""
        pays = await account.add(PAYS, "PAUSED", charges={PLAN_CHARGE: "ACTIVE"})
        await account.add(THIRD, "DISCONNECTED")
        await account.add(OTHER)

        assert who_pays(await account.status(OTHER)) == ("another_store", PAYS, "professional")
        assert pays.asked == ["charge"]
