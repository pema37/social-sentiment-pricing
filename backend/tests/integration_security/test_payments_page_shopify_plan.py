"""
The Payments page and a plan that Shopify bills (BUG-1113, 2026-12-29).

Free, or a plan paid with MNEE, was chosen there and the plan changed at once, here only. The Shopify
charge went on: the merchant paid for a plan that was Free, or twice. Its id stayed in the plan, so
the end of the charge, or of ActualPrice in that store, made a plan paid with MNEE Free.

Now the page leaves such a plan as it is while a store is known that Shopify may bill for it. When
there is none, only Free can be chosen, and the answer says that the store may go on being billed.
A plan that the page shows as Free already (Free, or on hold at Shopify) can be left for any other.

Until 2026-12-30 (BUG-1114) the page named MNEE as the payment method of such a plan, offered every
other one, and showed a plan on hold as Free without a word: GET /subscription says both now.

The real routes and services on SQLite, with the fixtures and helpers of
test_r2b_payments_confirm_retry.py; only Etherscan is replaced.
"""
# ruff: noqa: F811

import importlib
from datetime import UTC, datetime, timedelta

import pytest
from sqlmodel import select

from tests.integration_security.test_r2b_payments_confirm_retry import (  # noqa: F401  fixtures and helpers
    SUBSCRIBE,
    a_payment,
    confirm,
    etherscan_answers,
    payments,
    plans_of,
    receipt,
    shop,
    subscription_routes,
)

STORE = "merchant-main.myshopify.com"
CHARGE = "gid://shopify/AppSubscription/111"
NAME = "ActualPrice Professional"
PLAN = "/api/v1/payments/subscription"
TO_FREE = "/api/v1/payments/downgrade-to-free"

IF_UNINSTALLED = (
    "If you have uninstalled ActualPrice there, use the Shopify admin of another connected store or, "
    "if there is none, delete the store under Integrations and try again here."
)
BILLED_BY_SHOPIFY = (
    "Shopify bills one of your stores for ActualPrice, so your plan was not changed here. "
    "To change it, open ActualPrice in that store's Shopify admin. " + IF_UNINSTALLED
)
NOT_SOLD_BY_SHOPIFY = (
    "Shopify bills one of your stores for ActualPrice, and this plan is not sold there. "
    "Change to Free in that store's Shopify admin first, then choose this plan here. " + IF_UNINSTALLED
)
DOWNGRADE_FIRST = (
    "Your plan was paid through a Shopify store that is no longer connected here. "
    "Downgrade to Free first, then choose the new plan."
)
FREE_AND_MAYBE_BILLED = (
    "Your plan is Free now. It was paid through a Shopify store that is no longer connected here. "
    "If ActualPrice is still installed in that store, Shopify goes on billing it. "
    "Uninstall ActualPrice there to end the charge."
)

# What the page asks for, as (path, body), and what it is told while Shopify bills a store.
REFUSED = {
    "free": (TO_FREE, None, BILLED_BY_SHOPIFY),
    "starter": (SUBSCRIBE, {"tier": "starter"}, BILLED_BY_SHOPIFY),
    "enterprise": (SUBSCRIBE, {"tier": "enterprise"}, NOT_SOLD_BY_SHOPIFY),
}
# Plans with a Shopify charge, as (tier, status). Free had one when it was chosen here before BUG-1113.
BILLED_PLANS = [("professional", "active"), ("professional", "frozen"), ("free", "active")]
# Stores Shopify may still bill, as (status, token): a store that is only disconnected here keeps the app.
MAY_BE_BILLED = [("ACTIVE", None), ("ERROR", None), ("DISCONNECTED", None), ("ERROR", b"revoked")]
# What is left when none may be: nothing, a store that uninstalled the app, a shop name only typed in,
# somebody else's store, a store that is not Shopify's.
NOTHING_TO_BILL = {
    "no-store": None,
    "uninstalled": {"status": "DISCONNECTED", "token": b"revoked"},
    "only-typed-in": {"status": "DISCONNECTED", "token": b"pending", "scopes": []},
    "somebody-elses": {"owner": "other"},
    "another-platform": {"platform": "WOOCOMMERCE", "store_url": "https://shop.example.com"},
}


@pytest.fixture
def merchant(shop, db, tables):
    """has_plan(...) and has_store(...) store rows of the signed-in merchant; plan() reads (tier, charge, name)."""

    class Merchant:
        async def has_plan(self, tier="professional", charge=CHARGE, status="active", began=None):
            row = tables.Subscription(
                user_id=shop.merchant.id,
                tier=tier,
                status=status,
                shopify_charge_id=charge,
                shopify_plan_name=charge and NAME,
                current_period_start=began,
            )
            db.add(row)
            await db.commit()

        async def has_store(self, status="ACTIVE", token=None, **fields):
            encrypt = importlib.import_module("core.encryption").encrypt_token
            columns = {"platform": "SHOPIFY", "store_url": STORE, "scopes": ["write_products"], "owner": "merchant"}
            columns |= fields
            row = tables.Integration(
                user_id=getattr(shop, columns.pop("owner")).id,
                platform=tables.EcommercePlatform[columns.pop("platform")],
                status=tables.IntegrationStatus[status],
                access_token_encrypted=encrypt("shpat_a_token") if token is None else token,
                **columns,
            )
            db.add(row)
            await db.commit()

        async def plan(self):
            [row] = await plans_of(db, tables, shop.merchant)
            return row.tier, row.shopify_charge_id, row.shopify_plan_name

    return Merchant()


async def shown(shop):
    """What GET /subscription tells the page: the plan, who bills it, and the plan that is on hold."""
    response = await shop.client.get(PLAN)
    assert response.status_code == 200, response.text
    plan = response.json()
    return plan["tier"], plan["billed_through"], plan["on_hold_tier"]


async def said(shop, path, body=None):
    response = await shop.client.post(path, json=body or {})
    return response.status_code, response.json()


@pytest.mark.parametrize(("tier", "plan_status"), BILLED_PLANS)
@pytest.mark.parametrize(("path", "body", "refusal"), REFUSED.values(), ids=REFUSED)
@pytest.mark.parametrize(("status", "token"), MAY_BE_BILLED)
async def test_a_plan_shopify_bills_is_not_changed(
    shop, db, payments, merchant, status, token, path, body, refusal, tier, plan_status
):
    await merchant.has_plan(tier, status=plan_status)
    await merchant.has_store(status, token)

    code, answer = await said(shop, path, body)

    assert (code, answer["detail"]) == (400, refusal)
    assert await merchant.plan() == (tier, CHARGE, NAME)
    assert (await db.execute(select(payments))).scalars().all() == []  # nothing to pay was made


@pytest.mark.parametrize("left", NOTHING_TO_BILL.values(), ids=NOTHING_TO_BILL)
async def test_without_the_store_that_paid_only_free_can_be_chosen(shop, merchant, left):
    await merchant.has_plan()
    if left is not None:
        await merchant.has_store(**left)

    code, answer = await said(shop, SUBSCRIBE, {"tier": "starter"})
    assert (code, answer["detail"]) == (400, DOWNGRADE_FIRST)

    code, answer = await said(shop, TO_FREE)
    assert (code, answer["tier"], answer["message"]) == (200, "free", FREE_AND_MAYBE_BILLED)
    assert await merchant.plan() == ("free", None, None)  # the end of the charge ends no later plan

    assert (await said(shop, SUBSCRIBE, {"tier": "starter"}))[0] == 200
    assert (await shop.client.get(PLAN)).json()["message"] is None


@pytest.mark.parametrize(
    ("tier", "plan_status", "while_billed", "without_the_store"),
    [
        ("professional", "active", ("professional", "store", None), ("professional", "unconnected_store", None)),
        ("professional", "frozen", ("free", "store", "professional"), ("free", None, None)),
        ("free", "active", ("free", "store", None), ("free", None, None)),
        ("professional", "past_due", ("free", "store", None), ("free", None, None)),
    ],
    ids=["paid", "on-hold", "free-with-a-charge-left", "neither"],
)
class TestThePageIsToldThatShopifyBillsThePlan:
    @pytest.mark.parametrize(("status", "token"), MAY_BE_BILLED)
    async def test_while_a_store_may_be_billed(
        self, shop, merchant, status, token, tier, plan_status, while_billed, without_the_store
    ):
        await merchant.has_plan(tier, status=plan_status)
        await merchant.has_store(status, token)

        assert await shown(shop) == while_billed

    @pytest.mark.parametrize("left", NOTHING_TO_BILL.values(), ids=NOTHING_TO_BILL)
    async def test_when_no_store_can_be(self, shop, merchant, left, tier, plan_status, while_billed, without_the_store):
        await merchant.has_plan(tier, status=plan_status)
        if left is not None:
            await merchant.has_store(**left)

        assert await shown(shop) == without_the_store


@pytest.mark.parametrize("tier", [None, "free", "enterprise"])
async def test_the_page_is_told_nothing_of_a_plan_that_shopify_does_not_bill(shop, merchant, tier):
    if tier is not None:
        await merchant.has_plan(tier, charge=None)
    await merchant.has_store()

    assert await shown(shop) == (tier or "free", None, None)


@pytest.mark.parametrize("wanted", ["starter", "enterprise"])
@pytest.mark.parametrize(("tier", "status"), [("professional", "frozen"), ("free", "active")])
async def test_a_plan_the_page_shows_as_free_can_be_left_for_any_other(shop, merchant, tier, status, wanted):
    """The page has no button for Free then: "Downgrade to Free first" would lead nowhere."""
    await merchant.has_plan(tier, status=status)

    assert (await shop.client.get(PLAN)).json()["tier"] == "free"
    assert (await said(shop, SUBSCRIBE, {"tier": wanted}))[0] == 200


@pytest.mark.parametrize("tier", ["free", "starter"])
async def test_a_plan_without_a_shopify_charge_is_changed_as_before(shop, merchant, tier):
    await merchant.has_plan(tier, charge=None)
    await merchant.has_store()

    assert (await said(shop, SUBSCRIBE, {"tier": "enterprise"}))[0] == 200
    code, answer = await said(shop, TO_FREE)
    assert (code, answer["tier"], answer["message"]) == (200, "free", None)


async def test_a_merchant_who_never_had_a_plan_chooses_as_before(shop, merchant):
    await merchant.has_store()

    assert (await said(shop, SUBSCRIBE, {"tier": "starter"}))[0] == 200
    code, answer = await said(shop, TO_FREE)
    assert (code, answer["tier"], answer["message"]) == (200, "free", None)


@pytest.mark.parametrize(
    ("running", "paid_for", "after"),
    [
        ("starter", "professional", ("professional", None, None)),
        ("professional", "starter", ("professional", CHARGE, NAME)),
    ],
    ids=["a-better-plan-was-paid", "a-lower-one-was-paid"],
)
async def test_a_payment_asked_for_before_the_shopify_plan_began(
    shop, db, payments, network, merchant, caplog, running, paid_for, after
):
    """It counts, because the money was sent. Only a plan that it changes is not Shopify's any more."""
    payment = await a_payment(db, payments, shop.merchant, age=timedelta(hours=1), tier=paid_for)
    await merchant.has_plan(running, began=datetime.now(UTC) - timedelta(minutes=30))
    await merchant.has_store()
    etherscan_answers(network, receipt())

    assert (await confirm(shop, payment.id))["payment_status"] == "confirmed"

    assert await merchant.plan() == after
    assert (CHARGE in caplog.text) is (after[1] is None)  # the log keeps the id the plan forgets
