"""
A Shopify charge the merchant approved is activated even when their browser never comes back
to the billing page (R9-G; the open "billing return" entry, R7-D review finding 2).

Only verify_subscription activated a plan locally, and it runs only when the merchant's
browser returns to the billing page inside the admin and POST /verify succeeds (or the
returnUrl's signed state still holds). The return lands outside the embedded view, the state
expires after an hour, the token can be unusable, Shopify unreachable, the integration in
ERROR, the database down: then nothing ever activated the charge. The app_subscriptions/update
webhook's ACTIVE branch only re-activated a Subscription that already held that charge and
otherwise answered "Subscription not found". Shopify billed the approved plan while ActualPrice
kept the merchant on their previous plan (Free for a first subscription), with no repair.

Now two paths that need no browser record the charge, through the code POST /verify uses
(_activate_local_subscription), and only once Shopify confirms it:
  - the app_subscriptions/update webhook (ACTIVE) for a charge no local subscription holds;
  - GET /status, from the active subscriptions it already reads (no extra request).
In both, the charge must be the one the store's own integration started (create_subscription
keeps its id as pending_shopify_subscription_id), the integration ACTIVE and owned, and
Shopify, asked with that integration's own token, must list it among the app's active
subscriptions on that shop: status ACTIVE, not a test charge in production, and a plan name
that is one of the paid plans. The plan and its price come from SHOPIFY_PLANS, never from
the payload. A recording never lowers a plan Shopify may still bill: a lower plan is recorded
only once Shopify itself ended the held charge (TestALowerPlanShopifyAlreadyBills). When the
confirmation cannot be made, the webhook still answers 200, nothing changes, and the
integration keeps the pending charge id for GET /status to record later.

Real routes and service, SQLite (conftest.py here), a fake Shopify behind the network mock.
"""

import asyncio
import base64
import hashlib
import hmac
import importlib
import json
import logging
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

BILLING = "/api/v1/integrations/shopify/billing"
WEBHOOK = f"{BILLING}/webhook/subscriptions-update"

SHOP = "merchant-store.myshopify.com"
OTHER_SHOP = "other-store.myshopify.com"
TOKEN = "shpat_the_merchants_access_token"
OTHER_TOKEN = "shpat_the_other_shops_access_token"
CHARGE = "gid://shopify/AppSubscription/7001"
OTHER_CHARGE = "gid://shopify/AppSubscription/7002"
# Text only the remote side could have produced; it must reach neither a client nor the log.
REMOTE_TEXT = "REMOTE-r9g-<script>"

ACTIVATED = {"status": "acknowledged"}
NOT_FOUND = {"status": "acknowledged", "message": "Subscription not found"}
NOT_ACTIVATED = {"status": "acknowledged", "message": "Subscription not activated"}

PROFESSIONAL = ("professional", "active", "99.00", CHARGE, "ActualPrice Professional")
STARTER = ("starter", "active", "29.00", CHARGE, "ActualPrice Starter")
FREE = ("free", "active", "0.00", None, None)


def graphql_url(shop: str) -> str:
    return f"https://{shop}/admin/api/2025-10/graphql.json"


def billing_module():
    return importlib.import_module("services.integration.shopify_billing")


def subscription(charge=CHARGE, name="ActualPrice Professional", status="ACTIVE", test=True, **extra) -> dict:
    """An AppSubscription as currentAppInstallation.activeSubscriptions lists it."""
    return {
        "id": charge,
        "name": name,
        "status": status,
        "test": test,
        "trialDays": 14,
        "currentPeriodEnd": "2027-01-14T00:00:00Z",
        "createdAt": "2026-12-16T00:00:00Z",
        "lineItems": [],
        **extra,
    }


class FakeShopify:
    """
    One shop's Admin GraphQL API: its app installation's active subscriptions, each of which it
    also gives by its id. Remembers every request.
    """

    def __init__(self, token: str):
        self.token = token
        self.active = [subscription()]
        # Instead of the usual answer: a body (dict), an httpx.Response, or an exception to raise.
        self.answer: object = None
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Shopify-Access-Token"] == self.token
        body = json.loads(request.content)
        query = body["query"]
        assert "mutation" not in query  # nothing is ever changed on Shopify here
        if "node(id: $id)" in query:  # GET /status asks where a plan with another charge is paid (BUG-980)
            self.requests.append("charge")
            known = [entry for entry in self.active if entry["id"] == body["variables"]["id"]]
            return httpx.Response(200, json={"data": {"node": known[0] if known else None}})
        assert "currentAppInstallation" in query and "activeSubscriptions" in query, query
        self.requests.append("activeSubscriptions")
        if isinstance(self.answer, BaseException):
            raise self.answer
        if isinstance(self.answer, httpx.Response):
            return self.answer
        if self.answer is not None:
            return httpx.Response(200, json=self.answer)
        return httpx.Response(200, json={"data": {"currentAppInstallation": {"activeSubscriptions": self.active}}})


def signed_update(secret: str, charge: object = CHARGE, status: str = "ACTIVE", shop: str | None = SHOP, **extra):
    """The body and headers of an app_subscriptions/update Shopify signed with `secret`."""
    payload = {
        "app_subscription": {
            "admin_graphql_api_id": charge,
            "name": "ActualPrice Professional",
            "status": status,
            "admin_graphql_api_shop_id": "gid://shopify/Shop/1",
            **extra,
        }
    }
    body = json.dumps(payload).encode()
    digest = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
    headers = {"X-Shopify-Hmac-Sha256": digest, "Content-Type": "application/json"}
    if shop is not None:
        headers["X-Shopify-Shop-Domain"] = shop
    return body, headers


@pytest.fixture
async def world(make_app, routes, network, session_factory, db, tables, settings):
    """
    Two shops, each with a fake Shopify. world.account() makes a user with a local plan;
    world.integration() connects one of them to a shop, as create_subscription leaves it after
    starting a charge (pending_shopify_subscription_id) unless started=None.
    """
    encrypt = importlib.import_module("core.encryption").encrypt_token
    shopify = {SHOP: FakeShopify(TOKEN), OTHER_SHOP: FakeShopify(OTHER_TOKEN)}
    for shop, fake in shopify.items():
        network.answer("POST", graphql_url(shop), fake)
    tokens = {SHOP: TOKEN, OTHER_SHOP: OTHER_TOKEN}

    async def account(tier="free", charge=None, price=None, status="active"):
        user_id = uuid4()
        if tier is not None:
            db.add(
                tables.Subscription(
                    user_id=user_id,
                    tier=tier,
                    status=status,
                    monthly_price=price
                    or {"free": "0.00", "starter": "29.00", "professional": "99.00"}.get(tier, "0.00"),
                    shopify_charge_id=charge,
                    shopify_plan_name=None,
                )
            )
            await db.commit()
        return user_id

    async def integration(user_id, shop=SHOP, started=CHARGE, status=None, **fields):
        columns = {
            "user_id": user_id,
            "platform": tables.EcommercePlatform.SHOPIFY,
            "store_url": shop,
            "status": status or tables.IntegrationStatus.ACTIVE,
            "access_token_encrypted": encrypt(tokens[shop]),
            "scopes": ["read_products", "write_products"],
            "settings": {"pending_shopify_subscription_id": started, "pending_tier": "starter"} if started else {},
        }
        row = tables.Integration(**{**columns, **fields})
        db.add(row)
        await db.commit()
        return row.id

    async def plan(user_id):
        db.expire_all()
        row = (
            await db.execute(select(tables.Subscription).where(tables.Subscription.user_id == user_id))
        ).scalar_one_or_none()
        if row is None:
            return None
        return (row.tier, row.status, str(row.monthly_price), row.shopify_charge_id, row.shopify_plan_name)

    async def settings_of(integration_id):
        db.expire_all()
        return (await db.get(tables.Integration, integration_id)).settings

    async def everything():
        """Every subscription and integration row, as plain values: for "nothing changed"."""
        db.expire_all()
        subscriptions = sorted(
            (str(row.user_id), row.tier, row.status, str(row.monthly_price), row.shopify_charge_id, str(row.updated_at))
            for row in (await db.execute(select(tables.Subscription))).scalars().all()
        )
        integrations = sorted(
            (str(row.id), str(row.status), json.dumps(row.settings, sort_keys=True), str(row.updated_at))
            for row in (await db.execute(select(tables.Integration))).scalars().all()
        )
        return subscriptions, integrations

    webhooks = make_app(routes.shopify_billing_webhooks, session=session_factory)

    async def approve(charge=CHARGE, shop=SHOP, **extra):
        """Shopify's app_subscriptions/update for an approved (ACTIVE) charge."""
        body, headers = signed_update(settings.SHOPIFY_CLIENT_SECRET, charge, "ACTIVE", shop, **extra)
        return await webhooks.post(WEBHOOK, content=body, headers=headers)

    def as_user(user_id):
        return make_app(routes.shopify_billing, session=session_factory, user=SimpleNamespace(id=user_id))

    return SimpleNamespace(
        shopify=shopify[SHOP],
        other_shopify=shopify[OTHER_SHOP],
        network=network,
        db=db,
        tables=tables,
        settings=settings,
        account=account,
        integration=integration,
        plan=plan,
        settings_of=settings_of,
        everything=everything,
        approve=approve,
        webhooks=webhooks,
        as_user=as_user,
    )


def assert_nothing_remote_or_secret_logged(caplog):
    for record in caplog.records:
        if record.name == "httpx":  # the test client's own request lines
            continue
        message = record.getMessage()
        assert REMOTE_TEXT not in message, message
        assert TOKEN not in message and OTHER_TOKEN not in message, message
        assert record.exc_info is None, f"{record.name} logged a traceback: {message}"


def failing_commit_while_a_subscription_changes(real_commit):
    """AsyncSession.commit raising a database error whenever it would write a Subscription."""

    async def commit(self):
        if any(isinstance(row, billing_module().Subscription) for row in [*self.new, *self.dirty]):
            raise OperationalError("UPDATE subscriptions ...", {}, Exception(REMOTE_TEXT))
        return await real_commit(self)

    return commit


# ---------------------------------------------------------------------------
# The webhook
# ---------------------------------------------------------------------------


class TestTheWebhookActivatesAnApprovedCharge:
    async def test_a_charge_no_browser_verified_is_activated_once_shopify_confirms_it(self, world, caplog):
        """The bug: this answered "Subscription not found" and the merchant stayed on Free."""
        caplog.set_level(logging.INFO)
        merchant = await world.account("free")
        integration = await world.integration(merchant)

        response = await world.approve()

        assert (response.status_code, response.json()) == (200, ACTIVATED)
        assert await world.plan(merchant) == PROFESSIONAL
        assert world.shopify.requests == ["activeSubscriptions"]  # asked once, with the store's own token
        settings = await world.settings_of(integration)
        assert "pending_shopify_subscription_id" not in settings and "pending_tier" not in settings
        assert_nothing_remote_or_secret_logged(caplog)

    async def test_also_while_the_store_is_paused(self, world):
        """A pause does not end the charge, so an approval is recorded there as well (BUG-1141)."""
        merchant = await world.account("free")
        await world.integration(merchant, status=world.tables.IntegrationStatus.PAUSED)

        response = await world.approve()

        assert response.json() == ACTIVATED
        assert await world.plan(merchant) == PROFESSIONAL

    async def test_a_merchant_without_a_local_subscription_gets_one(self, world):
        merchant = await world.account(tier=None)
        await world.integration(merchant)

        response = await world.approve()

        assert response.json() == ACTIVATED
        assert await world.plan(merchant) == PROFESSIONAL

    async def test_a_plan_change_that_replaced_a_paid_plan_records_the_new_one(self, world):
        """Starter's charge was replaced by Professional (APPLY_IMMEDIATELY), and no browser verified it."""
        merchant = await world.account("starter", charge=OTHER_CHARGE)
        await world.integration(merchant)

        response = await world.approve()

        assert response.json() == ACTIVATED
        assert await world.plan(merchant) == PROFESSIONAL

    async def test_the_plan_and_price_are_what_shopify_reports_not_what_the_payload_says(self, world):
        """The payload names Professional at another price; Shopify lists the charge as Starter."""
        world.shopify.active = [subscription(name="ActualPrice Starter")]
        merchant = await world.account("free")
        await world.integration(merchant)

        response = await world.approve(name="ActualPrice Professional", price="1.00", tier="professional")

        assert response.json() == ACTIVATED
        assert await world.plan(merchant) == STARTER

    async def test_the_charge_is_found_in_shopifys_list_whatever_its_place(self, world):
        world.shopify.active = [subscription(OTHER_CHARGE, name="ActualPrice Starter"), subscription()]
        merchant = await world.account("free")
        await world.integration(merchant)

        assert (await world.approve()).json() == ACTIVATED
        assert await world.plan(merchant) == PROFESSIONAL

    async def test_a_bare_number_in_the_payload_is_the_same_charge(self, world):
        merchant = await world.account("free")
        await world.integration(merchant)

        assert (await world.approve(charge="7001")).json() == ACTIVATED
        assert await world.plan(merchant) == PROFESSIONAL


class TestIdempotent:
    async def test_a_replayed_webhook_changes_nothing_more_and_asks_shopify_nothing(self, world):
        merchant = await world.account("free")
        await world.integration(merchant)
        assert (await world.approve()).json() == ACTIVATED
        after_first = await world.everything()

        again = await world.approve()

        assert again.json() == ACTIVATED  # the existing branch: the subscription holds this charge
        assert await world.everything() == after_first
        assert world.shopify.requests == ["activeSubscriptions"]

    async def test_a_status_read_after_the_webhook_changes_nothing_more(self, world):
        merchant = await world.account("free")
        await world.integration(merchant)
        assert (await world.approve()).json() == ACTIVATED
        after_webhook = await world.everything()

        response = await world.as_user(merchant).get(f"{BILLING}/status", params={"shop_domain": SHOP})

        assert response.status_code == 200
        assert await world.everything() == after_webhook
        assert world.shopify.requests == ["activeSubscriptions", "activeSubscriptions"]  # the status read's own


class TestNothingIsActivatedWithoutShopifysConfirmation:
    @pytest.mark.parametrize(
        "listed",
        [
            [],
            [subscription(OTHER_CHARGE)],
            [subscription(status="FROZEN")],
            [subscription(status="PENDING")],
            [subscription(status="CANCELLED")],
            [{**subscription(), "id": None}],
            ["not an object"],
        ],
        ids=["none", "another-charge", "frozen", "pending", "cancelled", "no-id", "not-an-object"],
    )
    async def test_a_charge_shopify_does_not_list_as_active_is_not_activated(self, world, listed):
        world.shopify.active = listed
        merchant = await world.account("free")
        integration = await world.integration(merchant)
        before = await world.everything()

        response = await world.approve()

        assert (response.status_code, response.json()) == (200, NOT_ACTIVATED)
        assert await world.everything() == before
        assert (await world.settings_of(integration))["pending_shopify_subscription_id"] == CHARGE

    @pytest.mark.parametrize(
        "answer",
        [
            {"errors": [{"message": REMOTE_TEXT, "extensions": {"code": "INTERNAL_SERVER_ERROR"}}]},
            {"data": None},
            {"data": {"currentAppInstallation": None}},
            {"data": {"currentAppInstallation": {"activeSubscriptions": REMOTE_TEXT}}},
            httpx.Response(500, text=REMOTE_TEXT),
            httpx.Response(401, text=REMOTE_TEXT),
            httpx.ConnectError(REMOTE_TEXT),
            httpx.ReadTimeout(REMOTE_TEXT),
        ],
        ids=["errors", "no-data", "no-installation", "no-list", "500", "401", "no-connection", "timeout"],
    )
    async def test_when_shopify_cannot_confirm_it_the_webhook_answers_200_and_changes_nothing(
        self, world, answer, caplog
    ):
        caplog.set_level(logging.INFO)
        world.shopify.answer = answer
        merchant = await world.account("free")
        integration = await world.integration(merchant)
        before = await world.everything()

        response = await world.approve()

        assert (response.status_code, response.json()) == (200, NOT_ACTIVATED)
        assert REMOTE_TEXT not in response.text
        assert await world.everything() == before
        # Left for GET /status: the integration still holds the charge it started.
        assert (await world.settings_of(integration))["pending_shopify_subscription_id"] == CHARGE
        assert_nothing_remote_or_secret_logged(caplog)

    async def test_a_slow_shopify_does_not_hold_the_webhook_past_its_budget(self, world, monkeypatch, caplog):
        """Shopify wants the webhook answered within 5 seconds: the confirmation gives up first."""
        caplog.set_level(logging.INFO)
        shopify_service = importlib.import_module("services.integration.shopify_service")

        async def never_answers(*args, **kwargs):
            await asyncio.sleep(60)

        monkeypatch.setattr(shopify_service.ShopifyService, "_graphql", never_answers)
        monkeypatch.setattr(billing_module(), "WEBHOOK_CONFIRMATION_SECONDS", 0.05)
        merchant = await world.account("free")
        await world.integration(merchant)
        before = await world.everything()

        started = time.monotonic()
        response = await world.approve()

        assert time.monotonic() - started < 5
        assert (response.status_code, response.json()) == (200, NOT_ACTIVATED)
        assert await world.everything() == before
        assert any("TimeoutError" in record.getMessage() for record in caplog.records)

    async def test_the_shipped_budget_leaves_room_within_shopifys_five_seconds(self):
        assert 0 < billing_module().WEBHOOK_CONFIRMATION_SECONDS <= 3

    async def test_a_token_that_cannot_be_used_sends_nothing_and_only_asks_to_reconnect(self, world, caplog):
        """The store is set to ERROR (BUG-012); no plan changes, and the charge is kept for GET /status."""
        fernet = importlib.import_module("cryptography.fernet")
        merchant = await world.account("free")
        integration = await world.integration(
            merchant, access_token_encrypted=fernet.Fernet(fernet.Fernet.generate_key()).encrypt(TOKEN.encode())
        )
        subscriptions_before, _ = await world.everything()

        response = await world.approve()

        assert (response.status_code, response.json()) == (200, NOT_ACTIVATED)
        assert world.shopify.requests == []
        subscriptions, [(_, store_status, _, _)] = await world.everything()
        assert (subscriptions, store_status) == (subscriptions_before, "error")
        assert (await world.settings_of(integration))["pending_shopify_subscription_id"] == CHARGE
        assert_nothing_remote_or_secret_logged(caplog)

    async def test_an_integration_in_error_is_not_used_nor_its_token_read(self, world, monkeypatch):
        reads = []
        token_manager = importlib.import_module("services.integration.token_manager")
        real = token_manager.get_access_token

        async def recording(*args, **kwargs):
            reads.append(args)
            return await real(*args, **kwargs)

        monkeypatch.setattr(billing_module(), "get_access_token", recording)
        merchant = await world.account("free")
        await world.integration(
            merchant, status=world.tables.IntegrationStatus.ERROR, error_message="Stored credentials are invalid."
        )
        before = await world.everything()

        response = await world.approve()

        assert response.json() == NOT_ACTIVATED
        assert (reads, world.shopify.requests) == ([], [])
        assert await world.everything() == before

    async def test_a_database_failure_changes_nothing_and_is_logged_by_its_type(self, world, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        merchant = await world.account("free")
        integration = await world.integration(merchant)
        before = await world.everything()

        with monkeypatch.context() as patch:
            patch.setattr(AsyncSession, "commit", failing_commit_while_a_subscription_changes(AsyncSession.commit))
            response = await world.approve()

        assert (response.status_code, response.json()) == (200, NOT_ACTIVATED)
        assert await world.everything() == before
        assert (await world.settings_of(integration))["pending_shopify_subscription_id"] == CHARGE
        assert any("OperationalError" in record.getMessage() for record in caplog.records)
        assert_nothing_remote_or_secret_logged(caplog)


class TestOnlyTheStoreThatStartedTheCharge:
    async def test_an_integration_that_did_not_start_this_charge_activates_nothing_and_asks_nothing(self, world):
        merchant = await world.account("free")
        await world.integration(merchant, started=None)
        await world.integration(merchant, started=OTHER_CHARGE)
        before = await world.everything()

        response = await world.approve()

        assert response.json() == NOT_FOUND  # as before this change
        assert world.shopify.requests == []
        assert await world.everything() == before

    async def test_an_unclaimed_integration_activates_nothing(self, world):
        await world.integration(None)
        before = await world.everything()

        response = await world.approve()

        assert response.json() == NOT_ACTIVATED
        assert world.shopify.requests == []
        assert await world.everything() == before

    async def test_another_shops_integration_is_never_used(self, world):
        """The other shop's integration started a charge with this id; the update is for SHOP."""
        merchant = await world.account("free")
        await world.integration(merchant, shop=OTHER_SHOP)
        before = await world.everything()

        response = await world.approve(shop=SHOP)

        assert response.json() == NOT_FOUND
        assert (world.shopify.requests, world.other_shopify.requests) == ([], [])
        assert await world.everything() == before

    async def test_a_header_naming_another_shop_finds_only_that_shops_charges(self, world):
        """X-Shopify-Shop-Domain is not signed: naming another shop finds nothing that shop did not start."""
        merchant = await world.account("free")
        neighbour = await world.account("free")
        await world.integration(merchant)
        await world.integration(neighbour, shop=OTHER_SHOP, started=OTHER_CHARGE)
        before = await world.everything()

        response = await world.approve(shop=OTHER_SHOP)

        assert response.json() == NOT_FOUND
        assert (world.shopify.requests, world.other_shopify.requests) == ([], [])
        assert await world.everything() == before

    async def test_no_shop_header_activates_nothing(self, world):
        merchant = await world.account("free")
        await world.integration(merchant)
        before = await world.everything()

        response = await world.approve(shop=None)

        assert response.json() == NOT_FOUND
        assert await world.everything() == before

    async def test_of_two_accounts_on_the_shop_only_the_one_that_started_it_is_activated(self, world):
        bystander = await world.account("free")
        merchant = await world.account("free")
        await world.integration(bystander, started=None)
        await world.integration(merchant)

        response = await world.approve()

        assert response.json() == ACTIVATED
        assert await world.plan(merchant) == PROFESSIONAL
        assert await world.plan(bystander) == FREE

    async def test_two_accounts_holding_the_same_started_charge_activate_nothing(self, world):
        first = await world.account("free")
        second = await world.account("free")
        await world.integration(first)
        await world.integration(second)
        before = await world.everything()

        response = await world.approve()

        assert response.json() == NOT_ACTIVATED
        assert world.shopify.requests == []
        assert await world.everything() == before

    async def test_a_charge_another_account_already_holds_is_not_given_to_this_one(self, world):
        """Only reachable when the subscription row is not found by the webhook: GET /status."""
        holder = await world.account("professional", charge=CHARGE)
        merchant = await world.account("free")
        await world.integration(merchant)
        before = await world.everything()

        response = await world.as_user(merchant).get(f"{BILLING}/status", params={"shop_domain": SHOP})

        assert response.status_code == 200
        assert await world.everything() == before
        assert (await world.plan(holder))[3] == CHARGE


class TestOnlyWhatShopifyReportsIsRecorded:
    async def test_a_test_charge_is_never_recorded_in_production(self, world, monkeypatch):
        monkeypatch.setattr(world.settings, "ENVIRONMENT", "production")
        merchant = await world.account("free")
        await world.integration(merchant)
        before = await world.everything()

        response = await world.approve()

        assert response.json() == NOT_ACTIVATED
        assert await world.everything() == before

    async def test_a_real_charge_is_recorded_in_production(self, world, monkeypatch):
        monkeypatch.setattr(world.settings, "ENVIRONMENT", "production")
        world.shopify.active = [subscription(test=False)]
        merchant = await world.account("free")
        await world.integration(merchant)

        assert (await world.approve()).json() == ACTIVATED
        assert await world.plan(merchant) == PROFESSIONAL

    @pytest.mark.parametrize("test_flag", [None, "true", 1])
    async def test_an_unreadable_test_flag_is_not_recorded(self, world, test_flag):
        world.shopify.active = [subscription(test=test_flag)]
        merchant = await world.account("free")
        await world.integration(merchant)
        before = await world.everything()

        assert (await world.approve()).json() == NOT_ACTIVATED
        assert await world.everything() == before

    @pytest.mark.parametrize(
        "name", ["ActualPrice Free", "Professional", "ActualPrice Professional (legacy)", "", None, REMOTE_TEXT]
    )
    async def test_a_plan_that_is_not_one_of_the_paid_plans_is_not_recorded(self, world, name, caplog):
        world.shopify.active = [subscription(name=name)]
        merchant = await world.account("free")
        await world.integration(merchant)
        before = await world.everything()

        response = await world.approve()

        assert response.json() == NOT_ACTIVATED
        assert await world.everything() == before
        assert_nothing_remote_or_secret_logged(caplog)

    @pytest.mark.parametrize(
        ("held", "reported"),
        [
            ("professional", "ActualPrice Starter"),  # a plan paid otherwise (MNEE), or not yet cancelled
            ("enterprise", "ActualPrice Professional"),  # a tier Shopify billing does not know
            ("enterprise", "ActualPrice Starter"),
        ],
    )
    async def test_it_never_lowers_the_plan(self, world, held, reported):
        world.shopify.active = [subscription(name=reported)]
        merchant = await world.account(held, price="99.00")
        await world.integration(merchant)
        before = await world.everything()

        response = await world.approve()

        assert response.json() == NOT_ACTIVATED
        assert await world.everything() == before

    async def test_the_same_plan_on_a_new_charge_is_recorded(self, world):
        """Professional again, on a new charge: the old one is no longer what Shopify bills."""
        merchant = await world.account("professional", charge=OTHER_CHARGE)
        await world.integration(merchant)

        assert (await world.approve()).json() == ACTIVATED
        assert await world.plan(merchant) == PROFESSIONAL

    @pytest.mark.parametrize("status", ["CANCELLED", "DECLINED", "EXPIRED", "FROZEN", "PENDING"])
    async def test_other_updates_for_an_unrecorded_charge_still_change_nothing_and_ask_nothing(self, world, status):
        merchant = await world.account("free")
        await world.integration(merchant)
        before = await world.everything()
        body, headers = signed_update(world.settings.SHOPIFY_CLIENT_SECRET, CHARGE, status)

        response = await world.webhooks.post(WEBHOOK, content=body, headers=headers)

        assert response.json() == NOT_FOUND
        assert world.shopify.requests == []
        assert await world.everything() == before

    async def test_the_signature_is_still_checked_first(self, world, db):
        merchant = await world.account("free")
        await world.integration(merchant)
        before = await world.everything()
        body, headers = signed_update("not-the-secret")

        response = await world.webhooks.post(WEBHOOK, content=body, headers=headers)

        assert response.status_code == 401
        assert world.shopify.requests == []
        assert await world.everything() == before


# ---------------------------------------------------------------------------
# GET /status
# ---------------------------------------------------------------------------


class TestTheStatusReadRepairsWhatTheWebhookCouldNot:
    async def test_an_approved_charge_nothing_recorded_is_recorded_by_the_status_read(self, world):
        merchant = await world.account("free")
        integration = await world.integration(merchant)

        response = await world.as_user(merchant).get(f"{BILLING}/status", params={"shop_domain": SHOP})

        assert response.status_code == 200, response.text
        assert response.json()["has_active_subscription"] is True
        assert await world.plan(merchant) == PROFESSIONAL
        assert world.shopify.requests == ["activeSubscriptions"]  # no request more than before
        assert "pending_shopify_subscription_id" not in await world.settings_of(integration)

    async def test_also_without_a_shop_named(self, world):
        merchant = await world.account("free")
        await world.integration(merchant)

        response = await world.as_user(merchant).get(f"{BILLING}/status")

        assert response.status_code == 200
        assert await world.plan(merchant) == PROFESSIONAL

    async def test_a_webhook_that_could_not_confirm_is_repaired_by_the_next_status_read(self, world):
        merchant = await world.account("free")
        await world.integration(merchant)
        world.shopify.answer = httpx.ConnectError(REMOTE_TEXT)
        assert (await world.approve()).json() == NOT_ACTIVATED
        assert await world.plan(merchant) == FREE

        world.shopify.answer = None
        response = await world.as_user(merchant).get(f"{BILLING}/status", params={"shop_domain": SHOP})

        assert response.status_code == 200
        assert await world.plan(merchant) == PROFESSIONAL

    async def test_an_integration_back_from_error_is_repaired_by_the_status_read(self, world, db):
        merchant = await world.account("free")
        integration_id = await world.integration(merchant, status=world.tables.IntegrationStatus.ERROR)
        assert (await world.approve()).json() == NOT_ACTIVATED
        row = await db.get(world.tables.Integration, integration_id)
        row.status, row.error_message = world.tables.IntegrationStatus.ACTIVE, None  # the store was reconnected
        await db.commit()

        response = await world.as_user(merchant).get(f"{BILLING}/status", params={"shop_domain": SHOP})

        assert response.status_code == 200
        assert await world.plan(merchant) == PROFESSIONAL

    async def test_a_second_status_read_changes_nothing_more(self, world):
        merchant = await world.account("free")
        await world.integration(merchant)
        client = world.as_user(merchant)
        await client.get(f"{BILLING}/status", params={"shop_domain": SHOP})
        after_first = await world.everything()

        response = await client.get(f"{BILLING}/status", params={"shop_domain": SHOP})

        assert response.status_code == 200
        assert await world.everything() == after_first
        assert world.shopify.requests == ["activeSubscriptions", "activeSubscriptions"]

    async def test_an_active_subscription_this_store_did_not_start_is_reported_not_recorded(self, world):
        """As before: GET /status reports Shopify's subscription; only the store's own charge is recorded."""
        merchant = await world.account("free")
        await world.integration(merchant, started=None)
        before = await world.everything()

        response = await world.as_user(merchant).get(f"{BILLING}/status", params={"shop_domain": SHOP})

        assert response.json()["has_active_subscription"] is True
        assert await world.everything() == before

    async def test_another_accounts_charge_on_the_same_shop_is_not_recorded_for_the_caller(self, world):
        caller = await world.account("free")
        starter_of_the_charge = await world.account("free")
        await world.integration(caller, started=None)
        await world.integration(starter_of_the_charge)
        before = await world.everything()

        response = await world.as_user(caller).get(f"{BILLING}/status", params={"shop_domain": SHOP})

        assert response.status_code == 200
        assert await world.everything() == before

    async def test_a_test_charge_is_not_recorded_by_the_status_read_in_production(self, world, monkeypatch):
        monkeypatch.setattr(world.settings, "ENVIRONMENT", "production")
        merchant = await world.account("free")
        await world.integration(merchant)
        before = await world.everything()

        response = await world.as_user(merchant).get(f"{BILLING}/status", params={"shop_domain": SHOP})

        assert response.status_code == 200
        assert await world.everything() == before

    async def test_it_never_lowers_the_plan_either(self, world):
        world.shopify.active = [subscription(name="ActualPrice Starter")]
        merchant = await world.account("professional", price="99.00")
        await world.integration(merchant)
        before = await world.everything()

        response = await world.as_user(merchant).get(f"{BILLING}/status", params={"shop_domain": SHOP})

        assert response.status_code == 200
        assert await world.everything() == before

    async def test_a_database_failure_still_answers_the_status_and_changes_nothing(self, world, monkeypatch, caplog):
        caplog.set_level(logging.INFO)
        merchant = await world.account("free")
        await world.integration(merchant)
        before = await world.everything()

        with monkeypatch.context() as patch:
            patch.setattr(AsyncSession, "commit", failing_commit_while_a_subscription_changes(AsyncSession.commit))
            response = await world.as_user(merchant).get(f"{BILLING}/status", params={"shop_domain": SHOP})

        assert response.status_code == 200, response.text
        assert response.json()["has_active_subscription"] is True
        assert REMOTE_TEXT not in response.text
        assert await world.everything() == before
        assert any("OperationalError" in record.getMessage() for record in caplog.records)
        # Nothing more is read with the integration, which the rollback expired.
        assert not any("MissingGreenlet" in record.getMessage() for record in caplog.records)
        assert_nothing_remote_or_secret_logged(caplog)

    async def test_an_unreadable_answer_records_nothing(self, world):
        """An active subscription Shopify gave without its id: GET /status answers as before, nothing is recorded."""
        world.shopify.active = [{**subscription(), "id": None}, subscription()]
        merchant = await world.account("free")
        await world.integration(merchant)
        before = await world.everything()

        response = await world.as_user(merchant).get(f"{BILLING}/status", params={"shop_domain": SHOP})

        assert response.status_code == 200
        assert await world.everything() == before


# ---------------------------------------------------------------------------
# A lower plan Shopify has already put in place (R9-G review)
# ---------------------------------------------------------------------------


async def cancelled_update(world, charge=OTHER_CHARGE):
    """Shopify's app_subscriptions/update for a charge that ended (CANCELLED)."""
    body, headers = signed_update(world.settings.SHOPIFY_CLIENT_SECRET, charge, "CANCELLED")
    return await world.webhooks.post(WEBHOOK, content=body, headers=headers)


async def status_read(world, user_id):
    return await world.as_user(user_id).get(f"{BILLING}/status", params={"shop_domain": SHOP})


class TestALowerPlanShopifyAlreadyBills:
    """
    Professional is billed as OTHER_CHARGE; the merchant approves Starter (CHARGE) and their
    browser never comes back. create_subscription asks for APPLY_IMMEDIATELY ("Cancels the
    merchant's current app subscription immediately", Admin API 2026-01), so Shopify lists only
    Starter, and it does not guarantee the order of the ACTIVE and CANCELLED updates.

    The review's finding: ACTIVE(Starter) was refused as lowering the plan, then CANCELLED of
    the replaced charge moved the account to Free while Shopify billed Starter; with the
    CANCELLED update lost, the account stayed on Professional for good. Recording what Shopify
    bills once it no longer lists the held charge, on the only shop that charge can be on, is
    not the downgrade the never-lower rule guards against. Everything else still is.
    """

    @pytest.fixture(autouse=True)
    def starter_alone_is_billed(self, world):
        world.shopify.active = [subscription(name="ActualPrice Starter")]

    async def test_the_approval_before_the_old_charges_cancellation_ends_on_the_new_plan(self, world):
        merchant = await world.account("professional", charge=OTHER_CHARGE)
        integration = await world.integration(merchant)

        approved = await world.approve()
        cancelled = await cancelled_update(world)

        assert (approved.json(), cancelled.json()) == (ACTIVATED, NOT_FOUND)
        assert await world.plan(merchant) == STARTER
        assert "pending_shopify_subscription_id" not in await world.settings_of(integration)
        assert world.shopify.requests == ["activeSubscriptions"]

    async def test_the_approval_after_the_old_charges_cancellation_ends_on_the_new_plan(self, world):
        merchant = await world.account("professional", charge=OTHER_CHARGE)
        await world.integration(merchant)

        cancelled = await cancelled_update(world)
        assert await world.plan(merchant) == FREE
        approved = await world.approve()

        assert (cancelled.json(), approved.json()) == ({"status": "acknowledged"}, ACTIVATED)
        assert await world.plan(merchant) == STARTER

    async def test_replays_after_that_change_nothing_more(self, world):
        merchant = await world.account("professional", charge=OTHER_CHARGE)
        await world.integration(merchant)
        await world.approve()
        await cancelled_update(world)
        settled = await world.everything()

        replayed = await world.approve()
        cancelled_again = await cancelled_update(world)
        status = await status_read(world, merchant)

        assert (replayed.json(), cancelled_again.json(), status.status_code) == (ACTIVATED, NOT_FOUND, 200)
        assert await world.everything() == settled

    async def test_a_lost_cancellation_is_repaired_by_the_status_read(self, world):
        merchant = await world.account("professional", charge=OTHER_CHARGE)
        await world.integration(merchant)

        response = await status_read(world, merchant)

        assert response.status_code == 200
        assert response.json()["tier"] == "starter"
        assert await world.plan(merchant) == STARTER
        assert world.shopify.requests == ["activeSubscriptions"]  # no request more than before

    @pytest.mark.parametrize("held_status", ["ACTIVE", "FROZEN", "PENDING"])
    async def test_a_held_charge_shopify_still_lists_is_not_replaced_by_a_lower_plan(self, world, held_status):
        """Not replaced yet, or both billed: left to the merchant's own POST /verify."""
        world.shopify.active = [
            subscription(OTHER_CHARGE, status=held_status),
            subscription(name="ActualPrice Starter"),
        ]
        merchant = await world.account("professional", charge=OTHER_CHARGE)
        await world.integration(merchant)
        before = await world.everything()

        approved = await world.approve()
        status = await status_read(world, merchant)

        assert (approved.json(), status.status_code) == (NOT_ACTIVATED, 200)
        assert await world.everything() == before

    async def test_a_held_charge_stored_as_its_number_is_found_in_shopifys_list(self, world):
        world.shopify.active = [subscription(OTHER_CHARGE), subscription(name="ActualPrice Starter")]
        merchant = await world.account("professional", charge="7002")
        await world.integration(merchant)
        before = await world.everything()

        assert (await world.approve()).json() == NOT_ACTIVATED
        assert (await status_read(world, merchant)).status_code == 200
        assert await world.everything() == before

    async def test_a_list_with_an_entry_shopify_gave_no_id_for_keeps_the_held_plan(self, world):
        """The entry without an id may be the held charge: nothing proves Shopify ended it."""
        world.shopify.active = [subscription(name="ActualPrice Starter"), {**subscription(OTHER_CHARGE), "id": None}]
        merchant = await world.account("professional", charge=OTHER_CHARGE)
        await world.integration(merchant)
        before = await world.everything()

        assert (await world.approve()).json() == NOT_ACTIVATED
        assert (await status_read(world, merchant)).status_code == 200
        assert await world.everything() == before

    async def test_a_plan_shopify_does_not_bill_is_never_lowered(self, world):
        """Professional paid through MNEE: no Shopify charge, so Shopify's list says nothing about it."""
        merchant = await world.account("professional", charge=None)
        await world.integration(merchant)
        before = await world.everything()

        assert (await world.approve()).json() == NOT_ACTIVATED
        assert (await status_read(world, merchant)).status_code == 200
        assert await world.everything() == before

    async def test_a_tier_shopify_billing_does_not_know_is_never_replaced(self, world):
        merchant = await world.account("enterprise", charge=OTHER_CHARGE, price="499.00")
        await world.integration(merchant)
        before = await world.everything()

        assert (await world.approve()).json() == NOT_ACTIVATED
        assert (await status_read(world, merchant)).status_code == 200
        assert await world.everything() == before

    @pytest.mark.parametrize("other_shop", ["connected", "in-error", "uninstalled"])
    async def test_a_plan_that_may_be_billed_on_another_shop_is_never_lowered(self, world, other_shop):
        """activeSubscriptions is one shop's list: the held charge may be on the account's other shop."""
        fields = {
            "connected": {},
            "in-error": {"status": world.tables.IntegrationStatus.ERROR},
            "uninstalled": {"access_token_encrypted": b"revoked"},  # it held a token once
        }[other_shop]
        merchant = await world.account("professional", charge=OTHER_CHARGE)
        await world.integration(merchant, shop=OTHER_SHOP, started=None, **fields)
        await world.integration(merchant)
        before = await world.everything()

        assert (await world.approve()).json() == NOT_ACTIVATED
        assert world.other_shopify.requests == []
        assert (await status_read(world, merchant)).status_code == 200
        assert await world.everything() == before
        # The status also says which store pays for the plan (BUG-980): one in use is asked for the charge.
        assert world.other_shopify.requests == (["charge"] if other_shop == "connected" else [])

    async def test_another_shop_only_typed_in_never_billed_anything_and_does_not_block_it(self, world):
        """An integration that never completed OAuth (POST /oauth/init alone) holds no token and never did."""
        merchant = await world.account("professional", charge=OTHER_CHARGE)
        await world.integration(merchant, shop=OTHER_SHOP, started=None, access_token_encrypted=b"pending", scopes=[])
        await world.integration(merchant)

        assert (await world.approve()).json() == ACTIVATED
        assert await world.plan(merchant) == STARTER

    async def test_another_accounts_shop_does_not_count(self, world):
        neighbour = await world.account("free")
        await world.integration(neighbour, shop=OTHER_SHOP, started=None)
        merchant = await world.account("professional", charge=OTHER_CHARGE)
        await world.integration(merchant)

        assert (await world.approve()).json() == ACTIVATED
        assert await world.plan(merchant) == STARTER
        assert await world.plan(neighbour) == FREE
