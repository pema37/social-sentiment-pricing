"""
GET /api/v1/integrations/shopify/billing/callback works without a session (BUG-361).

This route is the returnUrl of appSubscriptionCreate: Shopify sends the merchant's
browser here after the charge is approved, adding `charge_id`. It required a login
(get_current_user), so a browser without a session for the backend host (the embedded
app keeps its session inside the Shopify admin's frame; many browsers block the cookie
there) got 401 right after approving, and the local plan changed only if the merchant
later reached the billing page signed in.

Now create_subscription() puts a `state` into the returnUrl: the user and the shop the
charge was started for, an expiry an hour ahead, and an HMAC keyed with a key derived
from JWT_SECRET_KEY. The callback checks it before anything else: a state the API did
not sign, or one that has expired, reaches neither the database nor Shopify. With a
state that holds, it asks Shopify, with that shop's stored token, for the charge
(node(id:)) and activates the local subscription only if Shopify reports it ACTIVE. A
session plays no part. Either way the browser then goes on to the billing page with
charge_id, as before, where a signed-in page still verifies it (POST /verify).

Shopify refuses a returnUrl over 255 characters ("Validation failed: Return url is too
long (maximum is 255 characters)"), and POST /subscribe then answers 400. So the state is
kept short (56 characters), and a returnUrl that would still be too long with it is sent
without it: the flow from before the state, completed by a signed-in billing page.

Real routes, real service, a real AsyncSession on SQLite, a fake Shopify behind the
network mock (conftest.py in this directory).
"""

import base64
import importlib
import json
import logging
import time
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.dialects import postgresql

BILLING = "/api/v1/integrations/shopify/billing"
CALLBACK = f"{BILLING}/callback"

VICTOR_SHOP = "victor-store.myshopify.com"
VICTOR_TOKEN = "shpat_victors_access_token"
MALLORY_SHOP = "mallory-store.myshopify.com"
MALLORY_TOKEN = "shpat_mallorys_access_token"
MALLORY_CHARGE = "gid://shopify/AppSubscription/222"
CHARGE = "23456789012"
CHARGE_GID = f"gid://shopify/AppSubscription/{CHARGE}"

# Shopify's limit on a returnUrl (see the module docstring).
SHOPIFY_RETURN_URL_LIMIT = 255
# The backend hosts in shopify.app.toml's redirect_urls. BACKEND_URL is one of them: the
# OAuth redirect_uri is built from it and has to be listed there. The first, the staging
# API on Railway, is the longest: 60 characters.
APP_TOML_BACKENDS = [
    "https://social-sentiment-pricing-staging-2ecd.up.railway.app",
    "https://social-sentiment-pricing.vercel.app",
    "https://ssp-staging.vercel.app",
]
# The longest shop host there is: a DNS label holds 63 characters at most.
LONGEST_SHOP = f"{'a' * 63}.myshopify.com"


def graphql_url(shop: str) -> str:
    return f"https://{shop}/admin/api/2025-10/graphql.json"


def billing_module():
    return importlib.import_module("services.integration.shopify_billing")


def session_cookie(user_id) -> dict[str, str]:
    """A real session (the access-token cookie get_current_user reads) for `user_id`."""
    token = importlib.import_module("core.security").create_access_token({"sub": str(user_id)})
    return {"Cookie": f"ssp_access_token={token}"}


def location(response) -> SimpleNamespace:
    parts = urlsplit(response.headers["location"])
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    assert len(pairs) == len(dict(pairs)), f"a parameter occurs twice: {parts.query}"
    return SimpleNamespace(page=f"{parts.scheme}://{parts.netloc}{parts.path}", query=dict(pairs))


class FakeShopify:
    """One shop's Admin GraphQL API for the billing operations; remembers what it was asked."""

    def __init__(self, shop: str):
        self.shop = shop
        self.status = "ACTIVE"
        self.plan = "ActualPrice Starter"
        self.knows_the_charge = True
        self.answer_with_errors = False
        self.requests: list[tuple[str, dict]] = []
        self.tokens: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.tokens.add(request.headers["X-Shopify-Access-Token"])
        body = json.loads(request.content)
        query, variables = body["query"], body.get("variables") or {}
        if "appSubscriptionCreate" in query:
            self.requests.append(("create", variables))
            data = {
                "appSubscriptionCreate": {
                    "userErrors": [],
                    "appSubscription": {"id": CHARGE_GID, "status": "PENDING"},
                    "confirmationUrl": f"https://{self.shop}/admin/charges/{CHARGE}/confirm_recurring",
                }
            }
        elif "node(" in query:
            self.requests.append(("check", variables))
            if self.answer_with_errors:
                return httpx.Response(200, json={"errors": [{"message": "Invalid global id"}]})
            node = {
                "id": variables["id"],
                "name": self.plan,
                "status": self.status,
                "test": True,
                "trialDays": 14,
                "currentPeriodEnd": "2027-01-11T00:00:00Z",
                "createdAt": "2026-12-11T00:00:00Z",
                "lineItems": [],
            }
            data = {"node": node if self.knows_the_charge else None}
        else:
            self.requests.append(("other", variables))
            data = {}
        return httpx.Response(200, json={"data": data})

    @property
    def checks(self) -> list[dict]:
        return [variables for operation, variables in self.requests if operation == "check"]


@pytest.fixture
async def world(make_app, routes, network, session_factory, db, tables):
    """
    Victor, a merchant on the free plan, and Mallory, another merchant on Professional:
    users, an ACTIVE Shopify integration each, a local subscription each.
    """
    encrypt = importlib.import_module("core.encryption").encrypt_token
    victor = tables.User(email="victor@example.test", hashed_password="not-used-here")
    mallory = tables.User(email="mallory@example.test", hashed_password="not-used-here")
    db.add_all([victor, mallory])
    await db.commit()

    def integration(owner, shop, token):
        return tables.Integration(
            user_id=owner,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url=shop,
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=encrypt(token),
        )

    rows = SimpleNamespace(
        victor_integration=integration(victor.id, VICTOR_SHOP, VICTOR_TOKEN),
        mallory_integration=integration(mallory.id, MALLORY_SHOP, MALLORY_TOKEN),
        victor_subscription=tables.Subscription(user_id=victor.id, tier="free", status="active", monthly_price="0.00"),
        mallory_subscription=tables.Subscription(
            user_id=mallory.id,
            tier="professional",
            status="active",
            monthly_price="99.00",
            shopify_charge_id=MALLORY_CHARGE,
        ),
    )
    db.add_all(vars(rows).values())
    await db.commit()

    victor_shopify, mallory_shopify = FakeShopify(VICTOR_SHOP), FakeShopify(MALLORY_SHOP)
    network.answer("POST", graphql_url(VICTOR_SHOP), victor_shopify)
    network.answer("POST", graphql_url(MALLORY_SHOP), mallory_shopify)

    async def reload():
        for row in vars(rows).values():
            await db.refresh(row)

    return SimpleNamespace(
        victor=victor.id,
        mallory=mallory.id,
        victor_shopify=victor_shopify,
        mallory_shopify=mallory_shopify,
        network=network,
        reload=reload,
        as_victor=make_app(routes.shopify_billing, session=session_factory, user=SimpleNamespace(id=victor.id)),
        browser=make_app(routes.shopify_billing, session=session_factory),  # the real sign-in: none unless a cookie
        **vars(rows),
    )


async def subscribe_as_victor(world) -> str:
    """POST /subscribe as Victor; returns the returnUrl the service sent to Shopify."""
    response = await world.as_victor.post(f"{BILLING}/subscribe", json={"tier": "starter"})
    assert response.status_code == 200, response.text
    [(operation, variables)] = world.victor_shopify.requests
    assert operation == "create"
    world.victor_shopify.requests.clear()
    return variables["returnUrl"]


async def move_victor_to(world, db, shop: str) -> FakeShopify:
    """Victor's integration on another shop; returns that shop's (fake) Shopify."""
    shopify = FakeShopify(shop)
    world.network.answer("POST", graphql_url(shop), shopify)
    world.victor_integration.store_url = shop
    db.add(world.victor_integration)
    await db.commit()
    return shopify


def shopify_redirect(return_url: str, charge_id: str = CHARGE) -> str:
    """Where Shopify sends the browser after the approval: the returnUrl with charge_id added."""
    parts = urlsplit(return_url)
    return f"{parts.path}?{parts.query}&charge_id={charge_id}"


async def assert_victor_still_on_free(world):
    await world.reload()
    assert (world.victor_subscription.tier, world.victor_subscription.shopify_charge_id) == ("free", None)
    assert world.victor_integration.settings["pending_tier"] == "starter"  # still waiting


def assert_mallory_left_alone(world):
    assert world.mallory_shopify.requests == []
    assert (world.mallory_subscription.tier, world.mallory_subscription.shopify_charge_id) == (
        "professional",
        MALLORY_CHARGE,
    )


# ---------------------------------------------------------------------------
# The returnUrl
# ---------------------------------------------------------------------------


class TestReturnUrl:
    async def test_subscribe_puts_a_signed_state_for_the_user_and_shop_into_it(self, world, settings):
        return_url = await subscribe_as_victor(world)

        parts = urlsplit(return_url)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{settings.BACKEND_URL}{CALLBACK}"
        query = dict(parse_qsl(parts.query))
        assert set(query) == {"shop", "state"}
        assert query["shop"] == VICTOR_SHOP
        returned = billing_module().read_billing_return_state(query["state"], query["shop"])
        assert (returned.user_id, returned.shop) == (world.victor, VICTOR_SHOP)
        for secret in (VICTOR_TOKEN, settings.JWT_SECRET_KEY):
            assert secret not in return_url

    @pytest.mark.parametrize("backend", APP_TOML_BACKENDS)
    async def test_it_fits_shopifys_limit_with_its_state_for_the_longest_shop(
        self, world, db, settings, monkeypatch, backend
    ):
        """
        The first state (87 characters) made the returnUrl 282 characters long for this shop
        on the staging host and 265 on the Vercel one: Shopify refuses those, and on the
        staging host POST /subscribe answered 400 to every shop name of 37 characters or more.
        """
        monkeypatch.setattr(settings, "BACKEND_URL", backend)
        shopify = await move_victor_to(world, db, LONGEST_SHOP)

        response = await world.as_victor.post(f"{BILLING}/subscribe", json={"tier": "starter"})

        assert response.status_code == 200, response.text
        [(operation, variables)] = shopify.requests
        assert operation == "create"
        return_url = variables["returnUrl"]
        assert len(return_url) <= SHOPIFY_RETURN_URL_LIMIT, len(return_url)
        assert set(dict(parse_qsl(urlsplit(return_url).query))) == {"shop", "state"}
        # ... and it does its work: back from Shopify without a session, the plan is activated
        shopify.requests.clear()
        back = await world.browser.get(shopify_redirect(return_url))
        assert back.status_code == 302, back.text
        assert shopify.checks == [{"id": CHARGE_GID}]
        await world.reload()
        assert (world.victor_subscription.tier, world.victor_subscription.shopify_charge_id) == ("starter", CHARGE_GID)

    async def test_one_that_would_be_too_long_with_its_state_is_sent_without_it(
        self, world, db, settings, monkeypatch, caplog
    ):
        """
        The returnUrl from before the state: Shopify takes it, and a signed-in billing page
        completes the plan (POST /verify). Better than a charge that cannot be created.
        """
        caplog.set_level(logging.WARNING, logger="services.integration.shopify_billing")
        backend = f"https://{'b' * 72}.example"  # 88 characters: 216 without the state, 279 with it
        monkeypatch.setattr(settings, "BACKEND_URL", backend)
        shopify = await move_victor_to(world, db, LONGEST_SHOP)

        response = await world.as_victor.post(f"{BILLING}/subscribe", json={"tier": "starter"})

        assert response.status_code == 200, response.text
        [(operation, variables)] = shopify.requests
        assert operation == "create"
        return_url = variables["returnUrl"]
        assert return_url == f"{backend}{CALLBACK}?shop={LONGEST_SHOP}"
        assert len(return_url) <= SHOPIFY_RETURN_URL_LIMIT
        logged = "\n".join(record.getMessage() for record in caplog.records)
        assert "without its state" in logged
        assert "state=" not in logged  # the state itself is not logged
        # Back from Shopify: forwarded to the billing page; nothing checked, nothing activated here
        shopify.requests.clear()
        back = await world.browser.get(shopify_redirect(return_url))
        assert back.status_code == 302, back.text
        assert back.headers["location"] == app_in_the_admin(settings, LONGEST_SHOP)  # BUG-601
        assert shopify.requests == []
        await world.reload()
        assert world.victor_subscription.tier == "free"

    @pytest.mark.parametrize("extra, kept", [(0, True), (1, False)], ids=["255-characters", "256-characters"])
    def test_the_state_is_left_out_only_past_255_characters(self, settings, monkeypatch, extra, kept):
        service = billing_module().ShopifyBillingService(None)  # building the URL uses no session
        monkeypatch.setattr(settings, "BACKEND_URL", "https://b.example")
        room = SHOPIFY_RETURN_URL_LIMIT - len(service._build_return_url(LONGEST_SHOP, VICTOR))
        backend = f"https://{'b' * (room + extra)}b.example"
        monkeypatch.setattr(settings, "BACKEND_URL", backend)

        return_url = service._build_return_url(LONGEST_SHOP, VICTOR)

        query = dict(parse_qsl(urlsplit(return_url).query))
        if kept:
            assert len(return_url) == SHOPIFY_RETURN_URL_LIMIT
            assert billing_module().read_billing_return_state(query["state"], query["shop"]).user_id == VICTOR
        else:
            assert return_url == f"{backend}{CALLBACK}?shop={LONGEST_SHOP}"


# ---------------------------------------------------------------------------
# Coming back from Shopify
# ---------------------------------------------------------------------------


class TestMerchantComingBackFromShopify:
    async def test_without_a_session_the_charge_is_checked_and_the_plan_activated(self, world, settings):
        return_url = await subscribe_as_victor(world)

        response = await world.browser.get(shopify_redirect(return_url))

        assert response.status_code == 302, response.text
        assert response.headers["location"] == app_in_the_admin(settings)  # BUG-601: back into the admin
        # Shopify was asked about this charge, with Victor's own token, before anything changed
        assert world.victor_shopify.checks == [{"id": CHARGE_GID}]
        assert world.victor_shopify.tokens == {VICTOR_TOKEN}
        await world.reload()
        subscription = world.victor_subscription
        assert (subscription.tier, subscription.status, subscription.monthly_price) == ("starter", "active", "29.00")
        assert (subscription.shopify_charge_id, subscription.shopify_plan_name) == (CHARGE_GID, "ActualPrice Starter")
        assert "pending_tier" not in world.victor_integration.settings
        assert_mallory_left_alone(world)

    async def test_a_session_of_another_account_changes_nothing_about_whose_plan_it_is(self, world):
        """The state names the account; the browser's session is not looked at."""
        return_url = await subscribe_as_victor(world)

        response = await world.browser.get(shopify_redirect(return_url), headers=session_cookie(world.mallory))

        assert response.status_code == 302, response.text
        await world.reload()
        assert (world.victor_subscription.tier, world.victor_subscription.shopify_charge_id) == ("starter", CHARGE_GID)
        assert_mallory_left_alone(world)

    async def test_the_merchants_own_session_works_as_well(self, world):
        return_url = await subscribe_as_victor(world)

        response = await world.browser.get(shopify_redirect(return_url), headers=session_cookie(world.victor))

        assert response.status_code == 302, response.text
        await world.reload()
        assert world.victor_subscription.tier == "starter"

    async def test_a_charge_id_given_as_a_gid_is_the_same_charge(self, world):
        return_url = await subscribe_as_victor(world)

        response = await world.browser.get(shopify_redirect(return_url, charge_id=CHARGE_GID))

        assert response.status_code == 302, response.text
        assert world.victor_shopify.checks == [{"id": CHARGE_GID}]
        await world.reload()
        assert world.victor_subscription.shopify_charge_id == CHARGE_GID

    @pytest.mark.parametrize("status", ["PENDING", "DECLINED", "EXPIRED", "CANCELLED", "FROZEN"])
    async def test_a_charge_shopify_does_not_report_active_activates_nothing(self, world, status, settings):
        return_url = await subscribe_as_victor(world)
        world.victor_shopify.status = status

        response = await world.browser.get(shopify_redirect(return_url))

        assert response.status_code == 302, response.text
        assert response.headers["location"] == app_in_the_admin(settings)  # BUG-601
        assert world.victor_shopify.checks == [{"id": CHARGE_GID}]
        await assert_victor_still_on_free(world)
        assert_mallory_left_alone(world)

    async def test_a_charge_shopify_does_not_know_for_this_shop_activates_nothing(self, world):
        """node(id:) answers null for an id this shop's token cannot read, e.g. another shop's charge."""
        return_url = await subscribe_as_victor(world)
        world.victor_shopify.knows_the_charge = False

        response = await world.browser.get(shopify_redirect(return_url, charge_id="222"))

        assert response.status_code == 302, response.text
        assert world.victor_shopify.checks == [{"id": MALLORY_CHARGE}]
        await assert_victor_still_on_free(world)
        assert_mallory_left_alone(world)

    async def test_an_answer_with_errors_activates_nothing(self, world):
        return_url = await subscribe_as_victor(world)
        world.victor_shopify.answer_with_errors = True

        response = await world.browser.get(shopify_redirect(return_url))

        assert response.status_code == 302, response.text
        await assert_victor_still_on_free(world)

    async def test_an_integration_no_longer_active_is_not_used(self, world, db, tables):
        return_url = await subscribe_as_victor(world)
        world.victor_integration.status = tables.IntegrationStatus.DISCONNECTED
        db.add(world.victor_integration)
        await db.commit()

        response = await world.browser.get(shopify_redirect(return_url))

        assert response.status_code == 302, response.text
        assert world.victor_shopify.requests == []  # the token of an integration that is not ACTIVE is not used
        await assert_victor_still_on_free(world)


class TestAReturnThatFailsStillReachesTheBillingPage:
    """
    BUG-361 follow-up. With a state that holds, an error while the return was completed
    answered 500 to the merchant who had just approved the charge on Shopify: a stored token
    that cannot be decrypted (encrypted under another ENCRYPTION_KEY, Bug 313.01) or a
    database error. Now the browser is forwarded to the billing page as for any return that
    does not complete here, nothing is activated, and the log names the error's type: not
    the state, not the token, not the error's text, and no traceback (Sentry would send the
    variables of its frames).
    """

    @pytest.fixture
    def logs(self, caplog):
        caplog.set_level(logging.INFO)
        return caplog

    @staticmethod
    def assert_forwarded(response, settings):
        assert response.status_code == 302, response.text
        assert response.headers["location"] == app_in_the_admin(settings)  # BUG-601: into the admin

    @staticmethod
    def assert_logged_without_secrets(logs, return_url):
        state = dict(parse_qsl(urlsplit(return_url).query))["state"]
        # Not httpx's: it logs the test client's own request line ("HTTP Request: GET <url>")
        for record in (record for record in logs.records if record.name != "httpx"):
            assert state not in record.getMessage()
            assert VICTOR_TOKEN not in record.getMessage()
            assert record.exc_info is None, f"{record.name} logged a traceback: {record.getMessage()}"

    async def test_a_token_stored_under_another_encryption_key(self, world, db, settings, logs):
        return_url = await subscribe_as_victor(world)
        fernet = importlib.import_module("cryptography.fernet")
        another_key = fernet.Fernet(fernet.Fernet.generate_key())
        world.victor_integration.access_token_encrypted = another_key.encrypt(VICTOR_TOKEN.encode())
        db.add(world.victor_integration)
        await db.commit()

        response = await world.browser.get(shopify_redirect(return_url))

        self.assert_forwarded(response, settings)
        assert world.victor_shopify.requests == []  # there was no token to ask with
        await assert_victor_still_on_free(world)
        assert_mallory_left_alone(world)
        logged = [record.getMessage() for record in logs.records if record.name == billing_module().logger.name]
        assert f"Verifying the Shopify subscription for {VICTOR_SHOP} failed (CredentialsInvalidError)" in logged
        self.assert_logged_without_secrets(logs, return_url)

    async def test_a_database_error(self, world, settings, logs, routes, monkeypatch):
        return_url = await subscribe_as_victor(world)
        operational_error = importlib.import_module("sqlalchemy.exc").OperationalError

        async def database_fails(self, user_id=None, shop_domain=None):
            raise operational_error(
                "SELECT integrations.access_token_encrypted FROM integrations WHERE integrations.user_id = ?",
                (str(user_id),),
                Exception("database is locked"),
            )

        monkeypatch.setattr(billing_module().ShopifyBillingService, "_get_shopify_integration", database_fails)

        response = await world.browser.get(shopify_redirect(return_url))

        self.assert_forwarded(response, settings)
        assert world.victor_shopify.requests == []
        await assert_victor_still_on_free(world)
        assert_mallory_left_alone(world)
        logged = [record.getMessage() for record in logs.records if record.name == routes.shopify_billing.logger.name]
        assert logged == [
            f"Shopify billing return for charge {CHARGE} failed (OperationalError); sending the browser on"
        ]
        assert all("SELECT" not in line and "locked" not in line for line in logged)
        self.assert_logged_without_secrets(logs, return_url)


# ---------------------------------------------------------------------------
# States that do not hold: nothing reaches the database or Shopify
# ---------------------------------------------------------------------------


def _state(user_id, shop=VICTOR_SHOP, **kwargs) -> str:
    return billing_module().make_billing_return_state(user_id, shop, **kwargs)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _with_mac_changed(state: str) -> str:
    user, expires_at, mac = state.split(".")
    return f"{user}.{expires_at}.{'B' if mac[0] == 'A' else 'A'}{mac[1:]}"


def _with_user(state: str, user_id) -> str:
    """The state with another user put in, written the way a state writes one (its 16 bytes, base64url)."""
    _user, rest = state.split(".", 1)
    return f"{_b64url(user_id.bytes)}.{rest}"


def _with_longer_life(state: str) -> str:
    user, expires_at, mac = state.split(".")
    return f"{user}.{int(expires_at) + 86_400}.{mac}"


def _signed_with_another_key(settings, monkeypatch, user_id) -> str:
    with monkeypatch.context() as patched:
        patched.setattr(settings, "JWT_SECRET_KEY", "another-deployments-secret-key-0123456789")
        return _state(user_id)


VICTOR, MALLORY = uuid4(), uuid4()

STATES_THAT_DO_NOT_HOLD = {
    "mac-changed": lambda settings, monkeypatch: (_with_mac_changed(_state(VICTOR)), VICTOR_SHOP),
    "another-user": lambda settings, monkeypatch: (_with_user(_state(VICTOR), MALLORY), VICTOR_SHOP),
    "another-shop": lambda settings, monkeypatch: (_state(VICTOR), MALLORY_SHOP),
    "longer-life": lambda settings, monkeypatch: (_with_longer_life(_state(VICTOR)), VICTOR_SHOP),
    "another-key": lambda settings, monkeypatch: (_signed_with_another_key(settings, monkeypatch, VICTOR), VICTOR_SHOP),
    "expired": lambda settings, monkeypatch: (
        _state(VICTOR, now=time.time() - billing_module().BILLING_RETURN_STATE_TTL_SECONDS - 5),
        VICTOR_SHOP,
    ),
    "access-token": lambda settings, monkeypatch: (
        importlib.import_module("core.security").create_access_token({"sub": str(VICTOR)}),
        VICTOR_SHOP,
    ),
    "garbage": lambda settings, monkeypatch: ("not-a-state", VICTOR_SHOP),
    "empty": lambda settings, monkeypatch: ("", VICTOR_SHOP),
    "no-shop": lambda settings, monkeypatch: (_state(VICTOR), None),
}


class TestStateThatDoesNotHold:
    @pytest.fixture
    def browser(self, make_app, routes, network, untouched_db):
        self.network, self.db = network, untouched_db
        return make_app(routes.shopify_billing, session=untouched_db)

    def assert_forwarded_and_nothing_else(self, response, settings, shop):
        assert response.status_code == 302, response.text
        if shop:  # BUG-601: back into the shop's admin
            assert response.headers["location"] == app_in_the_admin(settings, shop)
        else:  # no store name: the frontend's billing page, as before
            target = location(response)
            assert target.page == f"{settings.FRONTEND_URL}/settings/billing"
            assert target.query == {"charge_id": CHARGE}
        assert self.network.requests == []
        assert self.network.lookups == []
        assert self.db.used == []

    @pytest.mark.parametrize("session", [None, VICTOR], ids=["no-session", "victors-session"])
    @pytest.mark.parametrize("make", STATES_THAT_DO_NOT_HOLD.values(), ids=STATES_THAT_DO_NOT_HOLD.keys())
    async def test_is_forwarded_and_does_nothing_else(self, browser, settings, monkeypatch, make, session):
        state, shop = make(settings, monkeypatch)
        params = {"charge_id": CHARGE, "state": state, **({"shop": shop} if shop else {})}

        response = await browser.get(CALLBACK, params=params, headers=session_cookie(session) if session else {})

        self.assert_forwarded_and_nothing_else(response, settings, shop)

    @pytest.mark.parametrize("session", [None, VICTOR], ids=["no-session", "victors-session"])
    async def test_without_a_state_it_is_forwarded_as_before(self, browser, settings, session):
        """A returnUrl made before the state existed: a signed-in billing page verifies the charge (POST /verify)."""
        params = {"charge_id": CHARGE, "shop": VICTOR_SHOP}

        response = await browser.get(CALLBACK, params=params, headers=session_cookie(session) if session else {})

        self.assert_forwarded_and_nothing_else(response, settings, VICTOR_SHOP)

    @pytest.mark.parametrize(
        "charge_id",
        ["abc", "123abc", "١٢٣", "123\n", "gid://shopify/AppSubscription/", "gid://shopify/Shop/1", ""],
        ids=["letters", "mixed", "arabic-indic-digits", "trailing-newline", "gid-without-id", "other-gid", "empty"],
    )
    async def test_a_charge_id_that_is_not_one_is_refused(self, browser, charge_id):
        response = await browser.get(
            CALLBACK, params={"charge_id": charge_id, "shop": VICTOR_SHOP, "state": _state(VICTOR)}
        )

        assert (response.status_code, response.json()) == (400, {"detail": "Invalid charge_id format"})
        assert (self.network.requests, self.db.used) == ([], [])

    @pytest.mark.parametrize(
        "shop", ["attacker.example", f"{VICTOR_SHOP}.attacker.example", f"{VICTOR_SHOP}\n", "victor-store"]
    )
    async def test_a_shop_that_is_not_a_shop_host_is_refused(self, browser, shop):
        response = await browser.get(CALLBACK, params={"charge_id": CHARGE, "shop": shop, "state": _state(VICTOR)})

        assert (response.status_code, response.json()) == (400, {"detail": "Invalid shop domain format"})
        assert (self.network.requests, self.db.used) == ([], [])


# ---------------------------------------------------------------------------
# The state on its own (services/integration/shopify_billing.py)
# ---------------------------------------------------------------------------


class TestStateRules:
    NOW = 1_800_000_000.0

    def test_it_names_the_user_and_the_shop_it_was_made_for(self):
        state = _state(VICTOR, now=self.NOW)

        returned = billing_module().read_billing_return_state(state, VICTOR_SHOP, now=self.NOW)

        assert (returned.user_id, returned.shop) == (VICTOR, VICTOR_SHOP)

    def test_it_is_56_characters(self):
        """
        The user's 16 bytes and a 16-byte MAC, base64url (22 characters each), and the
        expiry: room in the returnUrl for the longest shop on the longest backend host.
        """
        state = _state(VICTOR, now=self.NOW)

        user, expires_at, mac = state.split(".")
        assert (len(state), len(user), expires_at, len(mac)) == (56, 22, str(int(self.NOW) + 3600), 22)
        assert user == _b64url(VICTOR.bytes)

    def test_each_state_has_one_spelling(self):
        """
        Another spelling of the same values is refused: what a state says has a single
        form (as anything that ever keeps track of used states will need).
        """
        module = billing_module()
        state = _state(VICTOR, now=self.NOW)
        user, expires_at, mac = state.split(".")
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
        # The last character of 16 bytes in base64url carries 4 unused bits: these decode the same
        user_spelled_otherwise = user[:-1] + alphabet[alphabet.index(user[-1]) ^ 1]
        mac_spelled_otherwise = mac[:-1] + alphabet[alphabet.index(mac[-1]) ^ 1]
        assert base64.urlsafe_b64decode(user_spelled_otherwise + "==") == VICTOR.bytes
        assert base64.urlsafe_b64decode(mac_spelled_otherwise + "==") == base64.urlsafe_b64decode(mac + "==")

        assert module.read_billing_return_state(state, VICTOR_SHOP, now=self.NOW) is not None
        for other in (
            f"{user_spelled_otherwise}.{expires_at}.{mac}",
            f"{user}.0{expires_at}.{mac}",
            f"{user}.{expires_at}.{mac_spelled_otherwise}",
        ):
            assert module.read_billing_return_state(other, VICTOR_SHOP, now=self.NOW) is None, other

    def test_it_lasts_an_hour(self):
        module = billing_module()
        state = _state(VICTOR, now=self.NOW)
        ttl = module.BILLING_RETURN_STATE_TTL_SECONDS

        assert ttl == 3600
        assert module.read_billing_return_state(state, VICTOR_SHOP, now=self.NOW + ttl - 1) is not None
        assert module.read_billing_return_state(state, VICTOR_SHOP, now=self.NOW + ttl) is None

    def test_a_state_made_by_a_clock_far_ahead_is_refused(self):
        """No state is accepted for longer than its life, whatever expiry it carries."""
        state = _state(VICTOR, now=self.NOW + 7200)

        assert billing_module().read_billing_return_state(state, VICTOR_SHOP, now=self.NOW) is None

    def test_it_is_keyed_with_the_servers_secret(self, settings, monkeypatch):
        state = _state(VICTOR, now=self.NOW)
        monkeypatch.setattr(settings, "JWT_SECRET_KEY", "the-key-after-a-rotation-0123456789abcdef")

        assert billing_module().read_billing_return_state(state, VICTOR_SHOP, now=self.NOW) is None

    def test_without_a_secret_there_is_no_state(self, settings, monkeypatch):
        state = _state(VICTOR, now=self.NOW)
        monkeypatch.setattr(settings, "JWT_SECRET_KEY", "")

        assert _state(VICTOR, now=self.NOW) is None
        assert billing_module().read_billing_return_state(state, VICTOR_SHOP, now=self.NOW) is None

    def test_it_is_not_a_session(self):
        """The state is no JWT: get_current_user cannot take it for a login."""
        security = importlib.import_module("core.security")

        assert security.decode_access_token(_state(VICTOR)) is None
        assert security.decode_refresh_token(_state(VICTOR)) is None


# ---------------------------------------------------------------------------
# Where the browser goes: into the Shopify admin (BUG-601, the return half)
# ---------------------------------------------------------------------------


def app_in_the_admin(settings, shop: str = VICTOR_SHOP) -> str:
    """The app inside the merchant's Shopify admin: what a return with a shop is sent to."""
    return f"https://admin.shopify.com/store/{shop.removesuffix('.myshopify.com')}/apps/{settings.SHOPIFY_CLIENT_ID}"


class TestTheReturnGoesBackIntoTheAdmin:
    """
    BUG-601: the return went to FRONTEND_URL/settings/billing at top level, outside the
    Shopify admin, where the standalone (MNEE) billing view ignores charge_id. Now a return
    with a shop goes to the app inside that shop's admin,
    https://admin.shopify.com/store/<store name>/apps/<SHOPIFY_CLIENT_ID>, with nothing
    added: no page path and no query (whether the admin passes them on to the frame is not
    known, and an unsigned parameter would break the signature the install route checks).
    The store name comes from the validated shop only. Without a client ID, or without a
    shop, the browser goes to the frontend's billing page with charge_id, and without the shop
    (2026-12-23): App Bridge moves a top-level page whose address names a shop into the admin.
    """

    @pytest.fixture
    def browser(self, make_app, routes, network, untouched_db):
        self.network, self.db = network, untouched_db
        return make_app(routes.shopify_billing, session=untouched_db)

    async def test_a_return_with_a_shop_goes_to_the_app_in_that_shops_admin(self, browser, settings):
        response = await browser.get(CALLBACK, params={"charge_id": CHARGE, "shop": VICTOR_SHOP})

        assert response.status_code == 302, response.text
        assert response.headers["location"] == app_in_the_admin(settings)
        assert (self.network.requests, self.db.used) == ([], [])

    async def test_a_charge_activated_here_goes_there_too(self, world, settings):
        return_url = await subscribe_as_victor(world)

        response = await world.browser.get(shopify_redirect(return_url))

        assert response.status_code == 302, response.text
        assert response.headers["location"] == app_in_the_admin(settings)
        await world.reload()
        assert (world.victor_subscription.tier, world.victor_subscription.shopify_charge_id) == ("starter", CHARGE_GID)

    async def test_a_return_whose_state_does_not_hold_goes_there_too(self, browser, settings):
        params = {"charge_id": CHARGE, "shop": VICTOR_SHOP, "state": "not-a-state"}

        response = await browser.get(CALLBACK, params=params)

        assert response.headers["location"] == app_in_the_admin(settings)
        assert (self.network.requests, self.db.used) == ([], [])

    async def test_the_shop_is_read_in_lower_case(self, browser, settings):
        response = await browser.get(CALLBACK, params={"charge_id": CHARGE, "shop": "Victor-Store.MyShopify.COM"})

        assert response.headers["location"] == "https://admin.shopify.com/store/victor-store/apps/test-client-id"

    async def test_the_longest_shop_name(self, browser, settings):
        response = await browser.get(CALLBACK, params={"charge_id": CHARGE, "shop": LONGEST_SHOP})

        assert response.headers["location"] == f"https://admin.shopify.com/store/{'a' * 63}/apps/test-client-id"

    async def test_nothing_of_the_query_is_passed_on(self, browser, settings):
        """Not the charge, not the state, and nothing a link could add (host, a path, another target)."""
        params = {
            "charge_id": CHARGE,
            "shop": VICTOR_SHOP,
            "state": "x" * 56,
            "host": "ZXZpbC5leGFtcGxlL2FkbWlu",
            "return_to": "https://evil.example/",
            "path": "/../../evil",
        }

        response = await browser.get(CALLBACK, params=params)

        target = urlsplit(response.headers["location"])
        assert (target.scheme, target.netloc) == ("https", "admin.shopify.com")
        assert target.path == "/store/victor-store/apps/test-client-id"
        assert (target.query, target.fragment) == ("", "")

    async def test_the_client_id_is_escaped_as_one_path_segment(self, browser, settings, monkeypatch):
        monkeypatch.setattr(settings, "SHOPIFY_CLIENT_ID", "a/b?c#d e")

        response = await browser.get(CALLBACK, params={"charge_id": CHARGE, "shop": VICTOR_SHOP})

        target = urlsplit(response.headers["location"])
        assert target.netloc == "admin.shopify.com"
        assert target.path == "/store/victor-store/apps/a%2Fb%3Fc%23d%20e"
        assert (target.query, target.fragment) == ("", "")

    @pytest.mark.parametrize("client_id", ["", "   ", None], ids=["empty", "blank", "none"])
    async def test_without_a_client_id_it_goes_to_the_billing_page_without_naming_the_shop(
        self, browser, settings, monkeypatch, client_id, caplog
    ):
        caplog.set_level(logging.WARNING)
        monkeypatch.setattr(settings, "SHOPIFY_CLIENT_ID", client_id)

        response = await browser.get(CALLBACK, params={"charge_id": CHARGE, "shop": VICTOR_SHOP})

        assert response.status_code == 302, response.text
        target = location(response)
        assert target.page == f"{settings.FRONTEND_URL}/settings/billing"
        assert target.query == {"charge_id": CHARGE}
        assert "shop" not in response.headers["location"]
        assert VICTOR_SHOP not in response.headers["location"]
        warnings = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
        assert any("SHOPIFY_CLIENT_ID is not set" in line for line in warnings), warnings

    async def test_without_a_shop_it_goes_where_it_went_before(self, browser, settings):
        """No shop, no store name: there is no admin to go back into."""
        response = await browser.get(CALLBACK, params={"charge_id": CHARGE})

        assert response.status_code == 302, response.text
        target = location(response)
        assert target.page == f"{settings.FRONTEND_URL}/settings/billing"
        assert target.query == {"charge_id": CHARGE}

    @pytest.mark.parametrize("shop", ["attacker.example", f"{VICTOR_SHOP}.attacker.example", "victor-store"])
    async def test_a_shop_that_is_not_a_shop_host_is_still_refused(self, browser, shop):
        response = await browser.get(CALLBACK, params={"charge_id": CHARGE, "shop": shop})

        assert (response.status_code, response.json()) == (400, {"detail": "Invalid shop domain format"})
        assert "location" not in response.headers


# ---------------------------------------------------------------------------
# What else is noted on the store
# ---------------------------------------------------------------------------

# What a product sync, an unlink and a merchant who replaces the products keep in the same `settings`.
NOTES = {"store_currency": "CAD", "unlinked_items": [["1", None, "a product"]], "replacing_products": True}
STARTED = {"pending_shopify_subscription_id": CHARGE_GID, "pending_tier": "starter"}


class TestTheStoresOtherNotes:
    """
    BUG-1133: the charge a store started is noted in its `settings`, which were written as they had
    been before Shopify answered. What another job had noted there meanwhile was gone.
    """

    @pytest.fixture
    def sent(self, world, sqlite, session_factory, tables, monkeypatch):
        """
        Another session notes NOTES on Victor's store while Shopify answers. What the database is
        sent after that, as PostgreSQL would get it (SQLite leaves row locks out).
        """
        shopify = importlib.import_module("services.integration.shopify_service").ShopifyService
        ask = shopify._graphql
        statements: list[str] = []

        async def ask_while_another_job_notes(self, *args, **kwargs):
            answer = await ask(self, *args, **kwargs)
            async with session_factory() as another_session:
                store = await another_session.get(tables.Integration, world.victor_integration.id)
                store.settings = {**(store.settings or {}), **NOTES}
                await another_session.commit()
            statements.clear()
            return answer

        def record(_conn, statement, _multiparams, _params, _options):
            statements.append(" ".join(str(statement.compile(dialect=postgresql.dialect())).split()))

        monkeypatch.setattr(shopify, "_graphql", ask_while_another_job_notes)
        event.listen(sqlite.engine.sync_engine, "before_execute", record)
        yield statements
        event.remove(sqlite.engine.sync_engine, "before_execute", record)

    @staticmethod
    def assert_the_store_is_locked_first(sent):
        """
        With the lock an UPDATE takes: the links a running sync inserts are not waited for. Before the
        plan is written: an uninstall writes the store and then the plan too.
        """
        assert "FROM integrations" in sent[0], sent
        assert sent[0].endswith("FOR NO KEY UPDATE"), sent

    async def test_outlast_the_start_of_a_charge(self, world, sent):
        await subscribe_as_victor(world)

        await world.reload()
        assert world.victor_integration.settings == {**NOTES, **STARTED}
        self.assert_the_store_is_locked_first(sent)

    async def test_outlast_its_activation(self, world, db, sent):
        world.victor_integration.settings = STARTED
        await db.commit()

        response = await world.as_victor.post(f"{BILLING}/verify", json={"charge_id": CHARGE})

        assert (response.status_code, response.json()["status"]) == (200, "active"), response.text
        await world.reload()
        assert world.victor_subscription.tier == "starter"
        assert world.victor_integration.settings == NOTES
        self.assert_the_store_is_locked_first(sent)
