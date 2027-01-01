"""
The billing routes tell "Shopify could not be asked" apart from what Shopify answered (BUG-507).

POST /verify answered status "declined" ("Subscription was not approved or is not yet
active.") whenever the charge could not be verified: also when the shop's stored access
token cannot be used (encrypted under another ENCRYPTION_KEY, the Bug 313.01 situation; a
placeholder; a refresh token Shopify refused), and when Shopify could not be reached or
answered with errors. The billing page then told a merchant who had just approved the charge
"Subscription Not Approved". Now such a charge is status "error" with a fixed text: reconnect
the store, or try again.

POST /subscribe, /change-plan and /cancel and GET /status read the token before their error
handling, so a token that cannot be used was a 500. They now answer 400 with the same
reconnect text, send nothing to Shopify and change nothing.

A create or cancel that failed answered the error's own text ("Failed to create
subscription: <what the error said>"). Both now answer a fixed text, and the log names the
error's type and, for an answer with errors, Shopify's documented error codes; never the
error's message.

The change to Free took an active subscription Shopify gave no id for as "nothing to
cancel" and moved the plan to Free; POST /cancel answered "No active Shopify subscription to
cancel." when Shopify's subscriptions could not be read. Both now say the subscription could
not be checked, and nothing changes.

One merchant on Professional, a real database (SQLite), the real routes and service, and a
fake Shopify behind the network mock (conftest.py here).
"""

import importlib
import json
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

BILLING = "/api/v1/integrations/shopify/billing"

SHOP = "merchant-store.myshopify.com"
TOKEN = "shpat_the_merchants_access_token"
REFRESH = "shprt_the_merchants_refresh_token"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
SUBSCRIPTION = "gid://shopify/AppSubscription/4321"
CHARGE = "5678"
CHARGE_GID = f"gid://shopify/AppSubscription/{CHARGE}"
# Where Shopify's billing return sends the browser, whatever its outcome: the app inside the shop's
# Shopify admin (_billing_return_target, BUG-601's return half; conftest.py here pins SHOPIFY_CLIENT_ID).
APP_IN_THE_ADMIN = "https://admin.shopify.com/store/merchant-store/apps/test-client-id"
# Text only the remote side could have produced; it must not come back to the merchant or into the log.
REMOTE_TEXT = "REMOTE-qx9k-<script>"

RECONNECT = (
    "ActualPrice can no longer use your Shopify store's connection, so your subscription could not be "
    "checked or changed. Reconnect your store under Integrations, then try again."
)
VERIFY_FAILED = "Could not verify your subscription with Shopify right now. Please try again."
CREATE_FAILED = "Could not start the subscription with Shopify right now. Please try again."
CANCEL_FAILED = (
    "Could not cancel your subscription with Shopify right now, so your plan was not changed. Please try again."
)
UNREADABLE = "Could not check your Shopify subscription right now, so your plan was not changed. Please try again."
NOTHING_TO_CANCEL = "No active Shopify subscription to cancel."


def graphql_url(shop: str) -> str:
    return f"https://{shop}/admin/api/2025-10/graphql.json"


def billing_module():
    return importlib.import_module("services.integration.shopify_billing")


# The operation each billing query or mutation is, by a word only its document holds.
OPERATIONS = [
    ("appSubscriptionCancel", "cancel"),
    ("appSubscriptionCreate", "create"),
    ("currentAppInstallation", "status"),
    ("node(", "check"),
]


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
        self.charge_status = "ACTIVE"
        # operation -> what to answer instead of the usual: a body (dict), an httpx.Response,
        # or an exception to raise (the request fails).
        self.answers: dict[str, object] = {}
        self.operations: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Shopify-Access-Token"] == TOKEN
        body = json.loads(request.content)
        query, variables = body["query"], body.get("variables") or {}
        operation = next(name for word, name in OPERATIONS if word in query)
        self.operations.append(operation)
        answer = self.answers.get(operation)
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        if answer is not None:
            return httpx.Response(200, json=answer)
        return httpx.Response(200, json={"data": self.data(operation, variables)})

    def data(self, operation: str, variables: dict) -> dict:
        if operation == "status":
            return {"currentAppInstallation": {"activeSubscriptions": self.active}}
        if operation == "cancel":
            return {
                "appSubscriptionCancel": {
                    "userErrors": [],
                    "appSubscription": {"id": SUBSCRIPTION, "status": "CANCELLED"},
                }
            }
        if operation == "create":
            return {
                "appSubscriptionCreate": {
                    "userErrors": [],
                    "appSubscription": {"id": CHARGE_GID, "status": "PENDING"},
                    "confirmationUrl": f"https://{SHOP}/admin/charges/{CHARGE}/confirm_recurring",
                }
            }
        return {
            "node": {
                "id": variables["id"],
                "name": "ActualPrice Starter",
                "status": self.charge_status,
                "test": True,
                "trialDays": 14,
                "currentPeriodEnd": "2027-01-14T00:00:00Z",
                "createdAt": "2026-12-14T00:00:00Z",
                "lineItems": [],
            }
        }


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
        merchant=merchant,
        shopify=shopify,
        network=network,
        plan=plan,
        db=db,
        integration=rows.integration,
        as_merchant=make_app(routes.shopify_billing, session=session_factory, user=SimpleNamespace(id=merchant)),
        browser=make_app(routes.shopify_billing, session=session_factory),
    )


UNCHANGED = ("professional", "active", "99.00", SUBSCRIPTION)


async def store_token(world, **columns):
    for name, value in columns.items():
        setattr(world.integration, name, value)
    world.db.add(world.integration)
    await world.db.commit()


async def make_the_token_unusable(world, kind: str) -> None:
    """The shop's stored token, made one that only reconnecting the store can replace."""
    if kind == "encrypted-under-another-key":  # Bug 313.01: ENCRYPTION_KEY changed since it was stored
        fernet = importlib.import_module("cryptography.fernet")
        await store_token(
            world, access_token_encrypted=fernet.Fernet(fernet.Fernet.generate_key()).encrypt(TOKEN.encode())
        )
    elif kind == "revoked":  # decrypt_token's placeholder for a token that was taken back
        await store_token(world, access_token_encrypted=b"revoked")
    elif kind == "refresh-token-refused":  # an expiring token to refresh, and Shopify refuses the refresh token
        encrypt = importlib.import_module("core.encryption").encrypt_token
        await store_token(
            world,
            refresh_token_encrypted=encrypt(REFRESH),
            token_expires_at=datetime.now(UTC) + timedelta(minutes=2),
        )
        world.network.answer("POST", TOKEN_URL, httpx.Response(401, json={"error": "invalid_request"}))
    else:
        raise AssertionError(kind)


async def make_the_token_expired_and_unrefreshable_for_now(world) -> None:
    """An expired token whose refresh Shopify does not answer just now (TokenRefreshUnavailableError)."""
    encrypt = importlib.import_module("core.encryption").encrypt_token
    await store_token(
        world,
        refresh_token_encrypted=encrypt(REFRESH),
        token_expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    world.network.answer("POST", TOKEN_URL, httpx.Response(503, text="Service Unavailable"))


UNUSABLE = ["encrypted-under-another-key", "revoked", "refresh-token-refused"]

# Shopify could not be asked, or what it answered cannot be read.
SHOPIFY_FAILURES = {
    "errors": {"errors": [{"message": REMOTE_TEXT, "extensions": {"code": "INTERNAL_SERVER_ERROR"}}]},
    "no-data": {"data": None},
    "server-error": httpx.Response(500, text=REMOTE_TEXT),
    "no-connection": httpx.ConnectError(REMOTE_TEXT),
}


def billing_log(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == billing_module().logger.name]


def assert_nothing_remote_or_secret_logged(caplog):
    for record in caplog.records:
        if record.name == "httpx":  # the test client's own request lines
            continue
        message = record.getMessage()
        assert REMOTE_TEXT not in message, message
        assert TOKEN not in message and REFRESH not in message, message
        assert record.exc_info is None, f"{record.name} logged a traceback: {message}"


# ---------------------------------------------------------------------------
# POST /verify
# ---------------------------------------------------------------------------


class TestVerify:
    @pytest.mark.parametrize("kind", UNUSABLE)
    async def test_a_token_that_cannot_be_used_asks_to_reconnect_the_store(self, world, kind, caplog):
        await make_the_token_unusable(world, kind)

        response = await world.as_merchant.post(f"{BILLING}/verify", json={"charge_id": CHARGE})

        assert response.status_code == 200, response.text
        assert response.json() == {"success": False, "status": "error", "tier": None, "message": RECONNECT}
        assert world.shopify.operations == []  # there was no token to ask with
        assert await world.plan() == UNCHANGED
        assert_nothing_remote_or_secret_logged(caplog)

    @pytest.mark.parametrize("answer", SHOPIFY_FAILURES.values(), ids=SHOPIFY_FAILURES.keys())
    async def test_when_shopify_cannot_be_asked_it_says_try_again(self, world, answer, caplog):
        world.shopify.answers["check"] = answer

        response = await world.as_merchant.post(f"{BILLING}/verify", json={"charge_id": CHARGE})

        assert response.status_code == 200, response.text
        assert response.json() == {"success": False, "status": "error", "tier": None, "message": VERIFY_FAILED}
        assert "check" in world.shopify.operations
        assert await world.plan() == UNCHANGED
        assert_nothing_remote_or_secret_logged(caplog)

    async def test_an_expired_token_that_cannot_be_refreshed_now_says_try_again(self, world):
        await make_the_token_expired_and_unrefreshable_for_now(world)

        response = await world.as_merchant.post(f"{BILLING}/verify", json={"charge_id": CHARGE})

        assert response.json() == {"success": False, "status": "error", "tier": None, "message": VERIFY_FAILED}
        assert world.shopify.operations == []
        assert await world.plan() == UNCHANGED

    @pytest.mark.parametrize("status", ["PENDING", "DECLINED", "EXPIRED"])
    async def test_a_charge_shopify_reports_not_active_is_still_declined(self, world, status):
        """Positive control: an answer Shopify gave is still read as before."""
        world.shopify.charge_status = status

        response = await world.as_merchant.post(f"{BILLING}/verify", json={"charge_id": CHARGE})

        assert response.json() == {
            "success": False,
            "status": "declined",
            "tier": "starter",
            "message": "Subscription was not approved or is not yet active.",
        }
        assert await world.plan() == UNCHANGED

    async def test_an_active_charge_is_still_activated(self, world):
        response = await world.as_merchant.post(f"{BILLING}/verify", json={"charge_id": CHARGE})

        assert response.json() == {
            "success": True,
            "status": "active",
            "tier": "starter",
            "message": "Subscription activated: starter plan",
        }
        assert (await world.plan())[0::3] == ("starter", CHARGE_GID)

    async def test_the_log_names_what_failed_and_its_type(self, world, caplog):
        caplog.set_level(logging.INFO)
        await make_the_token_unusable(world, "encrypted-under-another-key")

        await world.as_merchant.post(f"{BILLING}/verify", json={"charge_id": CHARGE})

        assert f"Verifying the Shopify subscription for {SHOP} failed (CredentialsInvalidError)" in billing_log(caplog)
        assert_nothing_remote_or_secret_logged(caplog)


# ---------------------------------------------------------------------------
# The other routes: an unusable token is a 400 that asks to reconnect, not a 500
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", UNUSABLE)
class TestEveryOtherRouteAsksToReconnect:
    @pytest.mark.parametrize(
        ("route", "body"),
        [
            ("subscribe", {"tier": "starter"}),
            ("change-plan", {"new_tier": "starter"}),
            ("subscribe", {"tier": "free"}),
            ("change-plan", {"new_tier": "free"}),
            ("cancel", {}),
        ],
        ids=["subscribe", "change-plan", "subscribe-free", "change-plan-free", "cancel"],
    )
    async def test_a_change(self, world, kind, route, body, caplog):
        await make_the_token_unusable(world, kind)

        response = await world.as_merchant.post(f"{BILLING}/{route}", json=body)

        assert (response.status_code, response.json()) == (400, {"detail": RECONNECT})
        assert world.shopify.operations == []
        assert await world.plan() == UNCHANGED
        assert not (world.integration.settings or {}).get("pending_tier")  # nothing was started either
        assert_nothing_remote_or_secret_logged(caplog)

    async def test_the_status(self, world, kind):
        await make_the_token_unusable(world, kind)

        response = await world.as_merchant.get(f"{BILLING}/status")

        assert (response.status_code, response.json()) == (400, {"detail": RECONNECT})
        assert world.shopify.operations == []
        assert await world.plan() == UNCHANGED


class TestAnExpiredTokenThatCannotBeRefreshedNow:
    """Not a reconnect (TokenRefreshUnavailableError is transient): each route says to try again."""

    @pytest.mark.parametrize(
        ("route", "body", "detail"),
        [
            ("subscribe", {"tier": "starter"}, CREATE_FAILED),
            ("change-plan", {"new_tier": "free"}, UNREADABLE),
            ("cancel", {}, UNREADABLE),
        ],
        ids=["subscribe", "change-plan-free", "cancel"],
    )
    async def test_a_change(self, world, route, body, detail):
        await make_the_token_expired_and_unrefreshable_for_now(world)

        response = await world.as_merchant.post(f"{BILLING}/{route}", json=body)

        assert (response.status_code, response.json()) == (400, {"detail": detail})
        assert world.shopify.operations == []
        assert await world.plan() == UNCHANGED

    async def test_the_status_is_answered_as_for_any_other_failure(self, world):
        await make_the_token_expired_and_unrefreshable_for_now(world)

        response = await world.as_merchant.get(f"{BILLING}/status")

        assert response.status_code == 200, response.text
        assert response.json()["has_active_subscription"] is False


# ---------------------------------------------------------------------------
# Failed creates and cancels: fixed texts; the log names the type and the documented codes
# ---------------------------------------------------------------------------


class TestFailuresAnswerAFixedText:
    @pytest.mark.parametrize("answer", SHOPIFY_FAILURES.values(), ids=SHOPIFY_FAILURES.keys())
    async def test_create(self, world, answer, caplog):
        world.shopify.answers["create"] = answer

        response = await world.as_merchant.post(f"{BILLING}/subscribe", json={"tier": "starter"})

        assert (response.status_code, response.json()) == (400, {"detail": CREATE_FAILED})
        assert await world.plan() == UNCHANGED
        assert not (world.integration.settings or {}).get("pending_tier")  # no pending subscription stored
        assert_nothing_remote_or_secret_logged(caplog)

    @pytest.mark.parametrize("answer", SHOPIFY_FAILURES.values(), ids=SHOPIFY_FAILURES.keys())
    async def test_cancel(self, world, answer, caplog):
        world.shopify.answers["cancel"] = answer

        response = await world.as_merchant.post(f"{BILLING}/cancel", json={})

        assert (response.status_code, response.json()) == (400, {"detail": CANCEL_FAILED})
        assert world.shopify.operations[0] == "status"
        assert "cancel" in world.shopify.operations
        assert await world.plan() == UNCHANGED
        assert_nothing_remote_or_secret_logged(caplog)

    async def test_the_log_names_the_documented_error_codes_only(self, world, caplog):
        caplog.set_level(logging.INFO)
        world.shopify.answers["create"] = {
            "errors": [
                {"message": REMOTE_TEXT, "extensions": {"code": "INTERNAL_SERVER_ERROR"}},
                {"message": REMOTE_TEXT, "extensions": {"code": f"FORGED\nline {REMOTE_TEXT}"}},
                {"message": REMOTE_TEXT},
                {"message": REMOTE_TEXT, "extensions": {"code": "INTERNAL_SERVER_ERROR"}},
            ]
        }

        await world.as_merchant.post(f"{BILLING}/subscribe", json={"tier": "starter"})

        assert billing_log(caplog) == [
            f"Creating the Shopify subscription for {SHOP} failed (ShopifyGraphQLError; error codes: "
            "INTERNAL_SERVER_ERROR, an undocumented code, an error without a code)"
        ]
        assert_nothing_remote_or_secret_logged(caplog)
        assert all("FORGED" not in record.getMessage() for record in caplog.records)

    async def test_an_error_without_codes_is_logged_by_its_type_as_before(self, world, caplog):
        caplog.set_level(logging.INFO)
        world.shopify.answers["cancel"] = httpx.ConnectError(REMOTE_TEXT)

        await world.as_merchant.post(f"{BILLING}/cancel", json={})

        assert f"Cancelling the Shopify subscription for {SHOP} failed (ConnectError)" in billing_log(caplog)


# ---------------------------------------------------------------------------
# What Shopify's subscriptions say when they cannot all be read
# ---------------------------------------------------------------------------


class TestASubscriptionThatCannotBeRead:
    @pytest.mark.parametrize(("route", "field"), [("subscribe", "tier"), ("change-plan", "new_tier")])
    async def test_an_active_one_without_its_id_is_not_nothing_to_cancel(self, world, route, field):
        """R4-D review: the change to Free downgraded locally, though Shopify reported a charge."""
        del world.shopify.active[0]["id"]

        response = await world.as_merchant.post(f"{BILLING}/{route}", json={field: "free"})

        assert (response.status_code, response.json()) == (400, {"detail": UNREADABLE})
        assert world.shopify.operations == ["status"]  # nothing cancelled
        assert await world.plan() == UNCHANGED

    async def test_cancel_of_an_active_one_without_its_id(self, world):
        del world.shopify.active[0]["id"]

        response = await world.as_merchant.post(f"{BILLING}/cancel", json={})

        assert (response.status_code, response.json()) == (400, {"detail": UNREADABLE})
        assert world.shopify.operations == ["status"]
        assert await world.plan() == UNCHANGED

    @pytest.mark.parametrize(
        "body",
        [
            {"errors": [{"message": REMOTE_TEXT}]},
            {"data": {"currentAppInstallation": None}},
            {"data": {"currentAppInstallation": {"activeSubscriptions": None}}},
        ],
        ids=["errors", "no-installation", "null-list"],
    )
    async def test_cancel_when_they_cannot_be_read_says_so(self, world, body):
        """It answered "No active Shopify subscription to cancel." for any of these."""
        world.shopify.answers["status"] = body

        response = await world.as_merchant.post(f"{BILLING}/cancel", json={})

        assert (response.status_code, response.json()) == (400, {"detail": UNREADABLE})
        assert world.shopify.operations == ["status"]
        assert await world.plan() == UNCHANGED

    async def test_cancel_when_shopify_reports_none_still_says_there_is_nothing_to_cancel(self, world):
        """Positive control: the list was read, and it is empty."""
        world.shopify.active = []

        response = await world.as_merchant.post(f"{BILLING}/cancel", json={})

        assert (response.status_code, response.json()) == (400, {"detail": NOTHING_TO_CANCEL})
        assert world.shopify.operations == ["status"]
        assert await world.plan() == UNCHANGED

    async def test_the_status_still_shows_an_active_one_without_its_id(self, world):
        """GET /status changes nothing, and shows what Shopify reported, as before."""
        del world.shopify.active[0]["id"]

        response = await world.as_merchant.get(f"{BILLING}/status")

        assert response.status_code == 200, response.text
        assert (response.json()["has_active_subscription"], response.json()["shopify_subscription_id"]) == (True, None)


# ---------------------------------------------------------------------------
# Shopify's return to GET /callback: still forwarded; the log says why nothing was activated
# ---------------------------------------------------------------------------


class TestBillingReturn:
    @pytest.fixture
    def return_path(self, world):
        state = billing_module().make_billing_return_state(world.merchant, SHOP)
        assert state
        return f"{BILLING}/callback?shop={SHOP}&state={state}&charge_id={CHARGE}"

    @pytest.mark.parametrize(
        ("prepare", "outcome"),
        [("unusable-token", "reconnect_required"), ("shopify-errors", "not_verified"), ("declined", "not_active")],
    )
    async def test_is_forwarded_and_logged_with_its_outcome(self, world, routes, return_path, caplog, prepare, outcome):
        caplog.set_level(logging.INFO)
        if prepare == "unusable-token":
            await make_the_token_unusable(world, "encrypted-under-another-key")
        elif prepare == "shopify-errors":
            world.shopify.answers["check"] = SHOPIFY_FAILURES["errors"]
        else:
            world.shopify.charge_status = "DECLINED"

        response = await world.browser.get(return_path)

        assert response.status_code == 302, response.text
        assert response.headers["location"] == APP_IN_THE_ADMIN
        assert await world.plan() == UNCHANGED
        route_log = [
            record.getMessage() for record in caplog.records if record.name == routes.shopify_billing.logger.name
        ]
        assert route_log == [f"Shopify billing return for charge {CHARGE}: {outcome}"]
        assert_nothing_remote_or_secret_logged(caplog)


# ---------------------------------------------------------------------------
# An integration the app has found broken (status ERROR): "reconnect", on every request
# ---------------------------------------------------------------------------
#
# R7-D review: the reconnect answer came only while the integration was still ACTIVE. What
# finds a token unusable moves the integration to ERROR: token_manager at once for a refresh
# token Shopify refused; the health poll (workers/tasks/sync_verification_tasks.py, every 30
# minutes) and the manual health check (api/v1/routes/integrations/operations.py) for a token
# get_access_token() cannot hand out (the Bug 313.01 situation) or one Shopify refused. The
# billing service looked up ACTIVE integrations only, so from then on it found none: POST
# /verify answered "declined" (the page: "Subscription Not Approved"), /subscribe "Please
# install the app first.", /cancel "No active Shopify subscription to cancel." and GET
# /status "no active subscription", while Shopify went on billing.

# What the app writes into error_message along with status ERROR. The integrations page offers
# "Reconnect this store" for every one of them (IntegrationCard.tsx), and billing asks for that
# same reconnect: it never uses an integration in ERROR, whatever made it so.
IN_ERROR = {
    "undecryptable": "Stored credentials are invalid. Please reconnect.",  # health poll, manual check
    "refresh-token-refused": "CREDENTIALS_INVALID_RECONNECT_REQUIRED",  # token_manager, the sync
    "revoked": "Shopify access token was revoked. Reconnect your store.",  # health check: 401
    "rate-limited": "Shopify API rate limit hit. Will retry automatically.",  # health check: 429
    "unreachable": "Could not reach the store. Check the store URL.",  # health check: any other failure
}

CHANGES = [
    ("subscribe", {"tier": "starter"}),
    ("change-plan", {"new_tier": "professional"}),
    ("subscribe", {"tier": "free"}),
    ("change-plan", {"new_tier": "free"}),
    ("cancel", {}),
]
CHANGE_IDS = ["subscribe", "change-plan", "subscribe-free", "change-plan-free", "cancel"]
NO_INTEGRATION = "No active Shopify integration found. Please install the app first."


async def put_in_error(world, tables, kind: str) -> None:
    """The integration as the app leaves it once it has found the store's connection broken (`kind`)."""
    if kind == "undecryptable":
        await make_the_token_unusable(world, "encrypted-under-another-key")
    elif kind == "refresh-token-refused":
        await make_the_token_unusable(world, "refresh-token-refused")
    # The others still hold the token Shopify takes: were it used, the fake Shopify would answer.
    await store_token(world, status=tables.IntegrationStatus.ERROR, error_message=IN_ERROR[kind])


@pytest.fixture
def token_reads(world, monkeypatch):
    """The integrations whose access token the billing service asked token_manager for."""
    module = billing_module()
    real = module.get_access_token
    read: list = []

    async def recording(db, integration, **kwargs):
        read.append(integration.id)
        return await real(db, integration, **kwargs)

    monkeypatch.setattr(module, "get_access_token", recording)
    return read


def billing_return_path(world) -> str:
    state = billing_module().make_billing_return_state(world.merchant, SHOP)
    assert state
    return f"{BILLING}/callback?shop={SHOP}&state={state}&charge_id={CHARGE}"


def route_log(caplog, routes) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == routes.shopify_billing.logger.name]


@pytest.mark.parametrize("kind", IN_ERROR)
class TestAnIntegrationInError:
    @pytest.mark.parametrize("body", [{"shop_domain": SHOP}, {}], ids=["as-the-page-sends-it", "without-a-shop"])
    async def test_verify_asks_to_reconnect(self, world, tables, token_reads, kind, body, caplog):
        await put_in_error(world, tables, kind)

        response = await world.as_merchant.post(f"{BILLING}/verify", json={"charge_id": CHARGE, **body})

        assert response.status_code == 200, response.text
        assert response.json() == {"success": False, "status": "error", "tier": None, "message": RECONNECT}
        assert (world.network.requests, token_reads) == ([], [])  # its token is neither read nor sent
        assert await world.plan() == UNCHANGED
        assert_nothing_remote_or_secret_logged(caplog)

    @pytest.mark.parametrize(("route", "body"), CHANGES, ids=CHANGE_IDS)
    async def test_a_change_asks_to_reconnect(self, world, tables, token_reads, kind, route, body, caplog):
        await put_in_error(world, tables, kind)

        response = await world.as_merchant.post(f"{BILLING}/{route}", json=body)

        assert (response.status_code, response.json()) == (400, {"detail": RECONNECT})
        assert (world.network.requests, token_reads) == ([], [])
        assert await world.plan() == UNCHANGED
        assert not (world.integration.settings or {}).get("pending_tier")
        assert_nothing_remote_or_secret_logged(caplog)

    @pytest.mark.parametrize("params", [{}, {"shop_domain": SHOP}], ids=["no-shop", "shop"])
    async def test_the_status_asks_to_reconnect(self, world, tables, token_reads, kind, params):
        await put_in_error(world, tables, kind)

        response = await world.as_merchant.get(f"{BILLING}/status", params=params)

        assert (response.status_code, response.json()) == (400, {"detail": RECONNECT})
        assert (world.network.requests, token_reads) == ([], [])

    async def test_the_billing_return_is_forwarded_and_logged_as_reconnect_required(
        self, world, tables, routes, token_reads, kind, caplog
    ):
        caplog.set_level(logging.INFO)
        await put_in_error(world, tables, kind)

        response = await world.browser.get(billing_return_path(world))

        assert response.status_code == 302, response.text
        assert response.headers["location"] == APP_IN_THE_ADMIN
        assert route_log(caplog, routes) == [f"Shopify billing return for charge {CHARGE}: reconnect_required"]
        assert (world.network.requests, token_reads) == ([], [])
        assert await world.plan() == UNCHANGED


class TestTheNextRequestAfterARefusedRefreshToken:
    """token_manager puts the integration in ERROR when Shopify refuses its refresh token: the next requests still ask to reconnect."""

    async def test_every_route(self, world, tables, routes, caplog):
        caplog.set_level(logging.INFO)
        await make_the_token_unusable(world, "refresh-token-refused")

        first = await world.as_merchant.post(f"{BILLING}/subscribe", json={"tier": "starter"})

        assert (first.status_code, first.json()) == (400, {"detail": RECONNECT})
        await world.db.refresh(world.integration)
        assert (world.integration.status, world.integration.error_message) == (
            tables.IntegrationStatus.ERROR,
            "CREDENTIALS_INVALID_RECONNECT_REQUIRED",
        )
        refresh_requests = [str(request.url) for request in world.network.requests]
        assert refresh_requests and set(refresh_requests) == {TOKEN_URL}

        changes = {
            route_id: await world.as_merchant.post(f"{BILLING}/{route}", json=body)
            for (route, body), route_id in zip(CHANGES, CHANGE_IDS, strict=True)
        }
        status = await world.as_merchant.get(f"{BILLING}/status")
        verify = await world.as_merchant.post(f"{BILLING}/verify", json={"charge_id": CHARGE, "shop_domain": SHOP})
        returned = await world.browser.get(billing_return_path(world))

        assert {route_id: (r.status_code, r.json()) for route_id, r in changes.items()} == {
            route_id: (400, {"detail": RECONNECT}) for route_id in CHANGE_IDS
        }
        assert (status.status_code, status.json()) == (400, {"detail": RECONNECT})
        assert verify.json() == {"success": False, "status": "error", "tier": None, "message": RECONNECT}
        assert returned.status_code == 302
        assert route_log(caplog, routes)[-1] == f"Shopify billing return for charge {CHARGE}: reconnect_required"
        # The refresh token was offered once, by the first request; nothing was sent since.
        assert [str(request.url) for request in world.network.requests] == refresh_requests
        assert world.shopify.operations == []
        assert await world.plan() == UNCHANGED
        assert_nothing_remote_or_secret_logged(caplog)

    async def test_the_log_names_the_integration_and_nothing_it_holds(self, world, tables, caplog):
        caplog.set_level(logging.INFO)
        await put_in_error(world, tables, "undecryptable")

        await world.as_merchant.post(f"{BILLING}/subscribe", json={"tier": "starter"})

        assert billing_log(caplog) == [
            f"Billing refused for integration {world.integration.id}: it is in error, so the store must be reconnected"
        ]
        assert all(IN_ERROR["undecryptable"] not in record.getMessage() for record in caplog.records)


class TestAnActiveIntegrationIsStillUsed:
    """Positive controls: an integration in ERROR never stands in for, or in the way of, an ACTIVE one."""

    @staticmethod
    async def add_in_error(world, tables, store_url: str, token: bytes = b"revoked") -> None:
        world.db.add(
            tables.Integration(
                user_id=world.merchant,
                platform=tables.EcommercePlatform.SHOPIFY,
                store_url=store_url,
                status=tables.IntegrationStatus.ERROR,
                error_message=IN_ERROR["undecryptable"],
                access_token_encrypted=token,
            )
        )
        await world.db.commit()

    async def test_a_store_reconnected_since_uses_its_active_integration(self, world, tables):
        """An old row of the same shop in ERROR does not matter once the shop has an ACTIVE one."""
        await self.add_in_error(world, tables, SHOP)

        status = await world.as_merchant.get(f"{BILLING}/status", params={"shop_domain": SHOP})
        verify = await world.as_merchant.post(f"{BILLING}/verify", json={"charge_id": CHARGE, "shop_domain": SHOP})

        assert status.json()["shopify_subscription_id"] == SUBSCRIPTION
        assert (verify.json()["success"], verify.json()["status"]) == (True, "active")
        assert world.shopify.operations == ["status", "check"]

    async def test_another_shop_in_error(self, world, tables):
        """Naming no shop still means the ACTIVE one; naming the shop in ERROR asks to reconnect that one."""
        other_shop = "merchant-outlet.myshopify.com"
        await self.add_in_error(world, tables, other_shop)

        unnamed = await world.as_merchant.get(f"{BILLING}/status")
        named = await world.as_merchant.get(f"{BILLING}/status", params={"shop_domain": other_shop})

        assert unnamed.json()["shopify_subscription_id"] == SUBSCRIPTION
        assert (named.status_code, named.json()) == (400, {"detail": RECONNECT})
        assert world.shopify.operations == ["status"]

    async def test_a_paused_store_still_shows_its_plan(self, world, tables):
        """A pause does not end the charge, and the merchant's other pages send them to this store (BUG-1141)."""
        await store_token(world, status=tables.IntegrationStatus.PAUSED)

        response = await world.as_merchant.get(f"{BILLING}/status", params={"shop_domain": SHOP})

        assert response.json()["shopify_subscription_id"] == SUBSCRIPTION
        assert world.shopify.operations == ["status"]

    @pytest.mark.parametrize(
        ("shop", "token", "answer"),
        [
            pytest.param("merchant-outlet.myshopify.com", b"pending", "the plan", id="never-connected"),
            pytest.param("merchant-outlet.myshopify.com", b"revoked", "reconnect", id="another-shop"),
            pytest.param(SHOP, b"revoked", "the plan", id="the-same-shop-before"),
        ],
    )
    async def test_a_paused_store_beside_a_connection_in_error(self, world, tables, shop, token, answer):
        """Only another shop that held a token may be billed as well: its plan is not known until it is reconnected."""
        await store_token(world, status=tables.IntegrationStatus.PAUSED)
        await self.add_in_error(world, tables, shop, token)

        response = await world.as_merchant.get(f"{BILLING}/status")

        if answer == "the plan":
            assert response.json()["shopify_subscription_id"] == SUBSCRIPTION
        else:
            assert response.status_code == 400
            assert world.shopify.operations == []

    async def test_a_disconnected_integration_is_still_no_integration(self, world, tables):
        """Only ERROR is the reconnect state: the merchant disconnected this one themselves."""
        await store_token(world, status=tables.IntegrationStatus.DISCONNECTED)

        response = await world.as_merchant.post(f"{BILLING}/subscribe", json={"tier": "starter"})

        assert (response.status_code, response.json()) == (400, {"detail": NO_INTEGRATION})
        assert world.network.requests == []
