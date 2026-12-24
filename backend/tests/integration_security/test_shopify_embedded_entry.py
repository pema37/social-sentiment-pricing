"""
The app opened from the Shopify admin: the backend entry path (R10-A, design R9 4.1).

shopify.app.toml's application_url is the backend's GET /api/v1/integrations/shopify/install,
and the admin loads it in its frame every time the app is opened. Until 2026-12-21 that
route wrote a new oauth_state on every opening and redirected the frame to Shopify's
authorize page, which does not render in a frame; after OAuth the callback sent the browser
to the frontend at top level, outside the admin (on "connected", or on the login page).

Now:
  1. GET /shopify/install with Shopify's signature and embedded=1 writes nothing and passes
     the frame on to the frontend: FRONTEND_URL/dashboard?embedded=1&shop=..&host=..
     (nothing else from the query: no id_token, hmac, timestamp, session, locale).
  2. POST /shopify/install/session starts OAuth for the embedded app, which cannot make a
     request Shopify signed: authenticated by the Shopify ID token (require_shopify_identity,
     the exchange's check), the shop is the token's, rate limited like /oauth/init. It
     answers the authorize URL for the app to open at top level, or 409
     SHOPIFY_CONNECT_JUST_FAILED when an attempt has just ended (unless retry=1).
  3. The states of the install routes start with "s.". Since 2026-12-23 they are signed and
     stored nowhere (BUG-813, BUG-818: test_shopify_install_state.py), and the start route
     reads the shop's integrations only for its loop guard.
  4. GET /shopify/install/<path> (signed, embedded=1): a deep link or a reload inside the
     admin goes to the same page of the frontend, or to /dashboard.
  5. The callback of a flow Shopify started (no state, or an "s." state) sends the browser
     back into the admin: https://admin.shopify.com/store/<name>/apps/<client id>. Flows
     started in the app (/oauth/init) keep their targets; `host` selects nothing.

Real routes, real services, a real AsyncSession on SQLite, the network replaced
(conftest.py). ID tokens are signed here with hmac and hashlib, as
test_r3b_embedded_session_route.py does.
"""

import base64
import hashlib
import hmac
import importlib
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlmodel import select

INSTALL = "/api/v1/integrations/shopify/install"
START = "/api/v1/integrations/shopify/install/session"
CALLBACK = "/api/v1/integrations/oauth/callback"
INIT = "/api/v1/integrations/oauth/init"

CLIENT_ID = "test-client-id"  # conftest.CLIENT_ID
CLIENT_SECRET = "test-client-secret-for-hmac"  # conftest.CLIENT_SECRET
FRONTEND_URL = "https://app.actualprice.test"  # conftest.FRONTEND_URL
BACKEND_URL = "https://api.actualprice.test"  # conftest.BACKEND_URL

SHOP = "my-store.myshopify.com"
OTHER_SHOP = "other-store.myshopify.com"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
CODE = "0907a61c0c8d55e99db179b68161bc00"
HOST = "YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvbXktc3RvcmU"  # base64 of admin.shopify.com/store/my-store
NEW_TOKEN = "shpat_token_of_this_authorization"
OLD_TOKEN = "shpat_token_the_merchant_had"

APP_IN_THE_ADMIN = f"https://admin.shopify.com/store/my-store/apps/{CLIENT_ID}"
SCOPES = "read_inventory,read_orders,read_products,write_products"

# What only Shopify's signed query carries besides shop and host: none of it may be passed on.
ID_TOKEN_IN_THE_QUERY = "eyJhbGciOiJIUzI1NiJ9.eyJkZXN0IjoibXktc3RvcmUifQ.c2lnbmF0dXJlLW9mLXRoZS1pZC10b2tlbg"
SESSION_IN_THE_QUERY = "a7f3c2d1e0b9a8f7e6d5c4b3a2f1e0d9"

# Words of an answer or of an exception's text: in no address the browser is sent to.
REMOTE_WORDS = "words-of-the-remote-answer"
# The message of the integrations page for each reason a code exchange fails.
FAILURE_MESSAGES = {
    "token_exchange_rejected": "Shopify did not accept the authorization. Please connect your store again.",
    "token_exchange_unreachable": "Could not reach Shopify to finish connecting the store. Please try again.",
    "token_exchange_bad_response": "Shopify returned an unexpected answer while connecting the store. Please try again.",
}

JUST_FAILED = {
    "message": "The last attempt to connect this store did not finish. Try again to connect it.",
    "error_code": "SHOPIFY_CONNECT_JUST_FAILED",
}
SESSION_INVALID = {
    "message": "The Shopify session could not be verified. Reload the app from your Shopify admin.",
    "error_code": "SHOPIFY_SESSION_INVALID",
}
SESSION_UNAVAILABLE = {
    "message": "Sign-in from the Shopify admin is not available right now. Please try again later.",
    "error_code": "SHOPIFY_SESSION_UNAVAILABLE",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def now() -> int:
    return int(time.time())


def install_params(**changes) -> dict[str, str]:
    """What Shopify sends to the app URL, before signing. None removes a parameter."""
    params = {"shop": SHOP, "host": HOST, "timestamp": str(now()), **changes}
    return {name: value for name, value in params.items() if value is not None}


def opened_in_the_admin(**changes) -> dict[str, str]:
    """What the admin sends when it loads the app in its frame (embedded=1, an ID token, a session, a locale)."""
    return install_params(
        embedded="1", id_token=ID_TOKEN_IN_THE_QUERY, session=SESSION_IN_THE_QUERY, locale="en", **changes
    )


def callback_params(**changes) -> dict[str, str]:
    params = {"code": CODE, "shop": SHOP, "timestamp": str(now()), **changes}
    return {name: value for name, value in params.items() if value is not None}


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def id_token(shop: str = SHOP, *, secret: str = CLIENT_SECRET, **changes) -> str:
    """A Shopify ID token for `shop`, issued now and good for a minute; `changes` replace claims."""
    issued = now()
    claims = {
        "iss": f"https://{shop}/admin",
        "dest": f"https://{shop}",
        "aud": CLIENT_ID,
        "sub": "73410295550001",
        "exp": issued + 60,
        "nbf": issued - 1,
        "iat": issued - 1,
        "jti": "f8912129-1af6-4cad-9ca3-76b0f7621087",
        "sid": "aaea182f2732d44c23057c0fea584021a4485b2bd25d3eb7fd349313ad24c685",
        **changes,
    }
    signing_input = f"{b64(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode())}.{b64(json.dumps(claims).encode())}"
    signature = hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{b64(signature)}"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def target(response) -> SimpleNamespace:
    """Where a redirect points: origin, path and the query as (name, value) pairs, in order."""
    parts = urlsplit(response.headers["location"])
    return SimpleNamespace(
        origin=f"{parts.scheme}://{parts.netloc}",
        path=parts.path,
        pairs=parse_qsl(parts.query, keep_blank_values=True),
        query=dict(parse_qsl(parts.query, keep_blank_values=True)),
    )


def authorize_query(url: str) -> dict[str, str]:
    parts = urlsplit(url)
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "admin.shopify.com", "/store/my-store/oauth/authorize")
    return dict(parse_qsl(parts.query))


def holds_for(state: str, shop: str) -> bool:
    """Whether the callback of `shop` accepts `state` as one of the install routes."""
    return importlib.import_module("services.integration.install_state").is_install_state_for(state, shop)


def decrypt(ciphertext: bytes) -> str:
    return importlib.import_module("core.encryption").decrypt_token(ciphertext)


def encrypt(plaintext: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(plaintext)


def signed_in(user) -> dict[str, str]:
    token = importlib.import_module("core.security").create_access_token({"sub": str(user.id)})
    return {"Cookie": f"ssp_access_token={token}"}


async def integrations(db, tables) -> list:
    db.expire_all()
    return list((await db.execute(select(tables.Integration))).scalars().all())


async def integration(db, tables, integration_id):
    [row] = [row for row in await integrations(db, tables) if row.id == integration_id]
    return row


async def add_integration(db, tables, **fields) -> UUID:
    defaults = {
        "platform": tables.EcommercePlatform.SHOPIFY,
        "store_url": SHOP,
        "status": tables.IntegrationStatus.DISCONNECTED,
        "access_token_encrypted": b"pending",
    }
    row = tables.Integration(**{**defaults, **fields})
    db.add(row)
    await db.commit()
    return row.id


def token_response() -> httpx.Response:
    return httpx.Response(200, json={"access_token": NEW_TOKEN, "scope": "read_products"})


def webhook_created(_request) -> httpx.Response:
    body = {
        "data": {"webhookSubscriptionCreate": {"webhookSubscription": {"id": "gid://shopify/W/1"}, "userErrors": []}}
    }
    return httpx.Response(200, json=body)


@pytest.fixture(scope="module", autouse=True)
def exchange_routes(real_application_modules):
    """
    The module of require_shopify_identity, which the start route imports when it runs.
    Imported here, before any test's `network` replaces httpx.AsyncClient: importing it
    runs api/v1/__init__.py, which imports every router of the application, and one of
    them subclasses httpx.AsyncClient at import (test_r3b_embedded_session_route.py
    imports api.v1.routes.auth the same way).
    """
    return importlib.import_module("api.v1.routes.auth_shopify")


@pytest_asyncio.fixture
async def people(db, tables):
    """The merchant who owns the shop and another signed-in account (plain values, not rows)."""

    async def account(name):
        user = tables.User(email=f"{name}@example.test", hashed_password="not-used-here", is_active=True)
        db.add(user)
        await db.commit()
        return SimpleNamespace(id=user.id)

    return SimpleNamespace(merchant=await account("merchant"), other=await account("other"))


@pytest.fixture
def app(make_app, routes, network, session_factory, signed):
    """The install and OAuth routes in one application, as main.py mounts them."""
    client = make_app(routes.shopify_install, routes.oauth, session=session_factory)

    async def open_in_the_admin(path: str = "", **changes):
        url = f"{INSTALL}/{path}" if path else INSTALL
        return await client.get(url, params=signed(opened_in_the_admin(**changes)))

    async def install(**changes) -> str:
        """Shopify's signed top-level request to the app URL; returns the state handed to Shopify."""
        response = await client.get(INSTALL, params=signed(install_params(**changes)))
        assert response.status_code == 307, response.text
        return authorize_query(response.headers["location"])["state"]

    async def start(token: str | None = None, **params):
        headers = bearer(token if token is not None else id_token())
        return await client.post(START, params=params, headers=headers)

    async def complete(headers=None, **params):
        """Shopify's signed redirect to the callback; nobody signed in unless `headers` say so."""
        return await client.get(CALLBACK, params=signed(callback_params(**params)), headers=headers or {})

    async def init(user):
        response = await client.post(INIT, json={"platform": "shopify", "store_url": SHOP}, headers=signed_in(user))
        assert response.status_code == 200, response.text
        return response.json()["state"]

    return SimpleNamespace(
        client=client,
        open_in_the_admin=open_in_the_admin,
        install=install,
        start=start,
        complete=complete,
        init=init,
        network=network,
    )


# ---------------------------------------------------------------------------
# 1. The admin loads the app: passed on to the frontend, nothing written
# ---------------------------------------------------------------------------


class TestTheAdminLoadsTheApp:
    @pytest.fixture
    def client(self, make_app, routes, network, untouched_db):
        self.network, self.db = network, untouched_db
        return make_app(routes.shopify_install, session=untouched_db)

    def assert_nothing_happened(self):
        assert self.network.requests == []
        assert self.network.lookups == []
        assert self.db.used == []

    async def test_goes_to_the_frontends_dashboard_with_embedded_shop_and_host_only(self, client, signed, settings):
        response = await client.get(INSTALL, params=signed(opened_in_the_admin()))

        assert response.status_code == 302, response.text
        where = target(response)
        assert (where.origin, where.path) == (settings.FRONTEND_URL, "/dashboard")
        assert where.pairs == [("embedded", "1"), ("shop", SHOP), ("host", HOST)]
        location = response.headers["location"]
        for value in (ID_TOKEN_IN_THE_QUERY, SESSION_IN_THE_QUERY, "hmac", "timestamp", "locale", "id_token"):
            assert value not in location
        self.assert_nothing_happened()  # no state written, no stub, no OAuth

    async def test_the_shop_passed_on_is_the_validated_shop_host(self, client, signed):
        response = await client.get(INSTALL, params=signed(opened_in_the_admin(shop="My-Store")))

        assert response.status_code == 302, response.text
        assert target(response).query["shop"] == SHOP
        self.assert_nothing_happened()

    async def test_the_signed_host_is_encoded_and_arrives_unchanged(self, client, signed):
        """
        base64 can hold + / and =; a host that names another site is only a value of the query,
        and "?", "#" or "=" in it cannot add or cut a parameter. (Not "&": the signer of these
        tests does not escape it as Shopify does, and Shopify's host is base64.)
        """
        for host in ("YWRt+aW4/c2hvcA==", b64(b"evil.example/store/x"), "a?next=https://evil.example/#x=1"):
            response = await client.get(INSTALL, params=signed(opened_in_the_admin(host=host)))

            assert response.status_code == 302, response.text
            where = target(response)
            assert (where.origin, where.path) == (FRONTEND_URL, "/dashboard")
            assert where.pairs == [("embedded", "1"), ("shop", SHOP), ("host", host)]
        self.assert_nothing_happened()

    async def test_without_a_host_only_embedded_and_shop(self, client, signed):
        response = await client.get(INSTALL, params=signed(opened_in_the_admin(host=None)))

        assert response.status_code == 302, response.text
        assert target(response).pairs == [("embedded", "1"), ("shop", SHOP)]
        self.assert_nothing_happened()

    async def test_an_unsigned_opening_is_refused_first(self, client):
        response = await client.get(INSTALL, params={**opened_in_the_admin(), "hmac": "0" * 64})

        assert (response.status_code, response.json()) == (401, {"detail": "Invalid HMAC signature"})
        self.assert_nothing_happened()

    async def test_a_stale_opening_is_refused(self, client, signed):
        response = await client.get(INSTALL, params=signed(opened_in_the_admin(timestamp=str(now() - 3600))))

        assert (response.status_code, response.json()) == (401, {"detail": "Invalid or expired timestamp"})
        self.assert_nothing_happened()

    async def test_a_host_that_is_not_a_shop_is_refused(self, client, signed):
        response = await client.get(INSTALL, params=signed(opened_in_the_admin(shop="attacker.example")))

        assert (response.status_code, response.json()) == (400, {"detail": "Invalid shop domain"})
        self.assert_nothing_happened()

    @pytest.mark.parametrize("embedded", ["0", "true", ""])
    async def test_only_embedded_1_is_an_opening_in_the_admin(
        self, make_app, routes, session_factory, signed, embedded
    ):
        """Anything else is the top-level install as before: Shopify's authorize page, with a state."""
        client = make_app(routes.shopify_install, session=session_factory)

        response = await client.get(INSTALL, params=signed(install_params(embedded=embedded)))

        assert response.status_code == 307, response.text
        assert authorize_query(response.headers["location"])["state"].startswith("s.")


class TestOpeningTheAppLeavesAConnectionInProgressAlone:
    async def test_the_state_of_a_connection_started_in_the_app_stays(self, app, db, tables, people):
        """Each opening used to write a new state: a callback in flight then got 400."""
        state = await app.init(people.merchant)
        [started] = await integrations(db, tables)
        updated = started.updated_at

        opened = await app.open_in_the_admin()

        assert opened.status_code == 302, opened.text
        [row] = await integrations(db, tables)
        assert (row.id, row.oauth_state, row.updated_at) == (started.id, state, updated)

    async def test_the_merchants_token_is_not_replaced_by_opening_the_app(self, app, db, tables, people):
        merchants = await add_integration(
            db,
            tables,
            user_id=people.merchant.id,
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=encrypt(OLD_TOKEN),
        )

        opened = await app.open_in_the_admin()

        assert target(opened).path == "/dashboard"
        row = await integration(db, tables, merchants)
        assert (row.oauth_state, decrypt(row.access_token_encrypted)) == (None, OLD_TOKEN)
        assert app.network.requests == []


# ---------------------------------------------------------------------------
# 3. The state says who started the flow
# ---------------------------------------------------------------------------


class TestTheStatePrefix:
    async def test_the_install_routes_states_start_with_s_dot_and_fit_the_column(self, app, db, tables):
        top_level = await app.install()
        started = authorize_query((await app.start()).json()["authorization_url"])["state"]

        column = tables.Integration.__table__.c.oauth_state.type.length
        for state in (top_level, started):
            assert state.startswith("s.")
            assert len(state) == 58 <= column  # "s.", the expiry, a nonce and the signature
        assert top_level != started

    async def test_the_states_of_oauth_init_have_no_dot(self, app, people):
        """secrets.token_urlsafe has no "." in its alphabet: an /oauth/init state can never look like one of these."""
        states = [await app.init(people.merchant) for _ in range(3)]

        assert all("." not in state for state in states)

    def test_the_callback_knows_the_install_routes_prefix(self, routes):
        """One definition, beside the states themselves (install_state.py)."""
        install_state = importlib.import_module("services.integration.install_state")
        assert install_state.INSTALL_STATE_PREFIX == "s."
        assert routes.oauth.INSTALL_STATE_PREFIX is install_state.INSTALL_STATE_PREFIX
        assert routes.oauth._started_by_shopify(install_state.make_install_state(SHOP)) is True


# ---------------------------------------------------------------------------
# 2. POST /shopify/install/session: the embedded app starts OAuth
# ---------------------------------------------------------------------------


class TestTheStartRouteRefusesWithoutAShopifySession:
    @pytest.fixture
    def client(self, make_app, routes, network, session_factory, sqlite):
        self.network, self.sqlite = network, sqlite
        return make_app(routes.shopify_install, session=session_factory)

    def assert_nothing_happened(self):
        assert self.sqlite.statements == []
        assert self.network.requests == []

    async def test_no_bearer_token(self, client):
        response = await client.post(START)

        assert (response.status_code, response.json()) == (401, {"detail": SESSION_INVALID})
        self.assert_nothing_happened()

    @pytest.mark.parametrize(
        "token",
        [
            pytest.param(lambda: id_token(secret="another-apps-secret"), id="wrong-secret"),
            pytest.param(lambda: id_token(aud="another-app"), id="another-audience"),
            pytest.param(lambda: id_token(exp=now() - 120), id="expired"),
            pytest.param(lambda: "not-a-jwt", id="garbage"),
        ],
    )
    async def test_a_token_that_does_not_verify(self, client, token):
        response = await client.post(START, headers=bearer(token()))

        assert (response.status_code, response.json()) == (401, {"detail": SESSION_INVALID})
        self.assert_nothing_happened()

    async def test_the_session_cookie_is_no_shopify_session(self, client):
        response = await client.post(START, headers={"Cookie": "ssp_access_token=anything"})

        assert response.status_code == 401
        self.assert_nothing_happened()

    async def test_without_the_apps_client_id(self, client, settings, monkeypatch):
        monkeypatch.setattr(settings, "SHOPIFY_CLIENT_ID", "")

        response = await client.post(START, headers=bearer(id_token()))

        assert (response.status_code, response.json()) == (503, {"detail": SESSION_UNAVAILABLE})
        self.assert_nothing_happened()

    async def test_a_get_never_reaches_it(self, client):
        """GET /shopify/install/session is the deep-link route: Shopify's signature, not an ID token."""
        response = await client.get(START, params={"shop": SHOP, "embedded": "1"}, headers=bearer(id_token()))
        without_a_shop = await client.get(START, headers=bearer(id_token()))

        assert (response.status_code, response.json()) == (401, {"detail": "Invalid HMAC signature"})
        assert without_a_shop.status_code == 422  # `shop` is required, as on GET /shopify/install
        assert "authorization_url" not in without_a_shop.text
        self.assert_nothing_happened()


class TestTheStartRoute:
    async def test_no_integration_yet_the_authorize_url_and_no_integration(self, app, db, tables, settings):
        response = await app.start()

        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        assert list(response.json()) == ["authorization_url"]
        query = authorize_query(response.json()["authorization_url"])
        assert query == {
            "client_id": settings.SHOPIFY_CLIENT_ID,
            "scope": SCOPES,
            "redirect_uri": f"{settings.BACKEND_URL}{CALLBACK}",
            "state": query["state"],
        }
        assert holds_for(query["state"], SHOP)
        assert await integrations(db, tables) == []  # the callback makes one, if the merchant comes back
        assert app.network.requests == []

    async def test_the_same_scopes_and_redirect_uri_as_the_install_route(self, app, signed):
        """One helper builds both: the scopes and the redirect URI cannot drift apart."""
        install = await app.client.get(INSTALL, params=signed(install_params()))
        response = await app.start()

        top_level = authorize_query(install.headers["location"])
        from_the_admin = authorize_query(response.json()["authorization_url"])
        assert from_the_admin.pop("state") != top_level.pop("state")
        assert (
            from_the_admin
            == top_level
            == {
                "client_id": CLIENT_ID,
                "scope": SCOPES,
                "redirect_uri": f"{BACKEND_URL}{CALLBACK}",
            }
        )

    async def test_the_connection_it_starts_continues_the_merchants_integration(self, app, db, tables, people):
        """choose_shop_integration: the merchant's connection before a row someone else registered in advance."""
        app.network.answer("POST", TOKEN_URL, token_response())
        app.network.answer("POST", GRAPHQL_URL, webhook_created)
        five_minutes_ago = datetime.now(UTC) - timedelta(minutes=5)
        registered = await add_integration(db, tables, user_id=people.other.id, updated_at=five_minutes_ago)
        merchants = await add_integration(
            db,
            tables,
            user_id=people.merchant.id,
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=encrypt(OLD_TOKEN),
            updated_at=five_minutes_ago,
        )

        response = await app.start()
        await app.complete(state=authorize_query(response.json()["authorization_url"])["state"])

        assert decrypt((await integration(db, tables, merchants)).access_token_encrypted) == NEW_TOKEN
        assert (await integration(db, tables, registered)).access_token_encrypted == b"pending"
        assert len(await integrations(db, tables)) == 2

    async def test_the_shop_is_the_tokens_whatever_the_request_says(self, app, db, tables):
        response = await app.client.post(
            START, params={"shop": OTHER_SHOP}, json={"shop": OTHER_SHOP}, headers=bearer(id_token())
        )

        assert response.status_code == 200, response.text
        state = authorize_query(response.json()["authorization_url"])["state"]  # my-store's authorize page
        assert (holds_for(state, SHOP), holds_for(state, OTHER_SHOP)) == (True, False)
        assert await integrations(db, tables) == []

    async def test_it_reads_the_shops_integrations_without_a_lock_and_writes_nothing(self, app, sqlite):
        """
        It used to wait for the shop's lock, which a callback holds while Shopify answers: there is
        nothing left to settle between the two.
        """
        response = await app.start()

        assert response.status_code == 200, response.text
        [read] = [statement.lstrip().upper() for statement in sqlite.statements]
        assert read.startswith("SELECT") and "FROM INTEGRATIONS" in read

    async def test_the_install_route_does_not_even_read_them(self, app, sqlite):
        await app.install()

        assert sqlite.statements == []

    async def test_nothing_of_the_id_token_is_logged(self, app, caplog):
        caplog.set_level(logging.WARNING, logger="aiosqlite")
        caplog.set_level(logging.DEBUG)
        token = id_token()

        assert (await app.start(token)).status_code == 200
        assert (await app.start(id_token(secret="wrong"))).status_code == 401

        logged = "\n".join(record.getMessage() for record in caplog.records)
        for part in token.split("."):
            assert part not in logged


class TestTheLoopGuard:
    """
    The exchange said "not linked" and the app wants to start OAuth. When a row of the shop was
    written less than 60 seconds ago, an attempt has just ended badly (a callback writes the row
    it continued, also when it fails): 409 unless retry=1.
    """

    NOW = 1_800_000_000

    @pytest.fixture(autouse=True)
    def clock(self, routes, monkeypatch):
        monkeypatch.setattr(routes.shopify_install, "time", SimpleNamespace(time=lambda: float(self.NOW)))

    def written(self, seconds_ago: float) -> datetime:
        return datetime.fromtimestamp(self.NOW - seconds_ago, UTC)

    @pytest.mark.parametrize(
        "row",
        [
            pytest.param({"status": "ERROR", "error_message": "Could not finish"}, id="failed-stub"),
            pytest.param({"status": "DISCONNECTED"}, id="disconnected-stub"),
            pytest.param({"status": "ACTIVE", "token": True}, id="active-owned-row"),
        ],
    )
    async def test_a_row_written_seconds_ago_without_a_state_is_a_failed_attempt(self, app, db, tables, people, row):
        fields = {
            "status": tables.IntegrationStatus[row["status"]],
            "error_message": row.get("error_message"),
            "updated_at": self.written(10),
        }
        if row.get("token"):
            fields.update(user_id=people.merchant.id, access_token_encrypted=encrypt(OLD_TOKEN))
        row_id = await add_integration(db, tables, **fields)

        response = await app.start()

        assert (response.status_code, response.json()) == (409, {"detail": JUST_FAILED})
        assert response.headers["cache-control"] == "no-store"
        after = await integration(db, tables, row_id)
        assert (after.oauth_state, after.updated_at) == (None, self.written(10))

    async def test_retry_1_starts_anyway(self, app, db, tables):
        row_id = await add_integration(db, tables, status=tables.IntegrationStatus.ERROR, updated_at=self.written(10))

        response = await app.start(retry="1")

        assert response.status_code == 200, response.text
        authorize_query(response.json()["authorization_url"])
        after = await integration(db, tables, row_id)
        assert (after.oauth_state, after.updated_at) == (None, self.written(10))

    @pytest.mark.parametrize("retry", ["0", "true", "yes", ""])
    async def test_only_retry_1_is_a_retry(self, app, db, tables, retry):
        await add_integration(db, tables, status=tables.IntegrationStatus.ERROR, updated_at=self.written(10))

        response = await app.start(retry=retry)

        assert (response.status_code, response.json()) == (409, {"detail": JUST_FAILED})

    @pytest.mark.parametrize(("seconds_ago", "refused"), [(59, True), (60, False), (3600, False), (-30, True)])
    async def test_the_edge(self, app, db, tables, seconds_ago, refused):
        await add_integration(db, tables, status=tables.IntegrationStatus.ERROR, updated_at=self.written(seconds_ago))

        response = await app.start()

        assert response.status_code == (409 if refused else 200), response.text

    @pytest.mark.parametrize(("seconds_ago", "refused"), [(10, True), (300, False)])
    async def test_a_state_in_the_row_makes_no_difference(self, app, db, tables, people, seconds_ago, refused):
        """
        One of POST /oauth/init whose connection was never completed stays for good: it used to
        switch the guard off for the shop.
        """
        row_id = await add_integration(
            db, tables, user_id=people.other.id, oauth_state="left-behind", updated_at=self.written(seconds_ago)
        )

        response = await app.start()

        assert response.status_code == (409 if refused else 200), response.text
        after = await integration(db, tables, row_id)
        assert (after.oauth_state, after.updated_at) == ("left-behind", self.written(seconds_ago))

    async def test_every_row_of_the_shop_counts_however_its_address_was_typed(self, app, db, tables, people):
        """
        Which one the last callback continued is not known here. It used to look at the first in
        rank only: the merchant's. The one just written is neither that nor the first or last stored.
        """
        an_hour_ago = self.written(3600)
        await add_integration(db, tables, user_id=people.other.id, updated_at=an_hour_ago)
        failed = await add_integration(
            db,
            tables,
            user_id=people.other.id,
            store_url="my-store",
            status=tables.IntegrationStatus.ERROR,
            updated_at=an_hour_ago,
        )
        await add_integration(
            db,
            tables,
            user_id=people.merchant.id,
            access_token_encrypted=encrypt(OLD_TOKEN),
            updated_at=an_hour_ago,
        )
        assert (await app.start()).status_code == 200

        just_written = update(tables.Integration).where(tables.Integration.id == failed)
        await db.execute(just_written.values(updated_at=self.written(10)))
        await db.commit()
        response = await app.start()

        assert (response.status_code, response.json()) == (409, {"detail": JUST_FAILED})

    async def test_another_shops_rows_do_not_count(self, app, db, tables):
        await add_integration(
            db,
            tables,
            store_url=OTHER_SHOP,
            status=tables.IntegrationStatus.ERROR,
            updated_at=self.written(10),
        )

        assert (await app.start()).status_code == 200

    async def test_no_row_at_all(self, app, db, tables):
        """An install that was never completed leaves none, so the merchant can start again at once."""
        first = await app.start()
        second = await app.start()

        assert (first.status_code, second.status_code) == (200, 200), first.text + second.text
        assert await integrations(db, tables) == []


class TestAFailingConnectionCannotLoop:
    """
    The app starts OAuth by itself, the code exchange fails, and the callback sends the browser
    back into the admin, where the app would start again. The callback's write to the
    integration is what stops it, also when the failure changes nothing else there.
    """

    @pytest_asyncio.fixture(params=["no-integration-yet", "a-working-connection", "a-paused-one-without-a-token"])
    async def the_shops_integration(self, request, db, tables, people):
        if request.param == "no-integration-yet":
            return  # the callback makes one
        working = request.param == "a-working-connection"
        await add_integration(
            db,
            tables,
            user_id=people.merchant.id,
            status=tables.IntegrationStatus.ACTIVE if working else tables.IntegrationStatus.PAUSED,
            access_token_encrypted=encrypt(OLD_TOKEN) if working else b"revoked",
            updated_at=datetime.now(UTC) - timedelta(hours=1),
        )

    @pytest.mark.parametrize("with_a_state", [True, False], ids=["with-a-state", "without-a-state"])
    async def test_the_next_automatic_start_is_refused_each_time(
        self, app, db, tables, the_shops_integration, with_a_state
    ):
        app.network.answer("POST", TOKEN_URL, httpx.Response(400, json={"error": "invalid_request"}))

        for _attempt in range(2):
            started = await app.start()
            assert started.status_code == 200, started.text
            state = authorize_query(started.json()["authorization_url"])["state"]
            failed = await app.complete(state=state if with_a_state else None)
            assert (failed.status_code, failed.headers["location"]) == (302, APP_IN_THE_ADMIN)

            again = await app.start()
            assert (again.status_code, again.json()) == (409, {"detail": JUST_FAILED})

            # An hour later the app is opened again, and the exchange fails in the same way.
            an_hour_ago = datetime.now(UTC) - timedelta(hours=1)
            await db.execute(update(tables.Integration).values(updated_at=an_hour_ago))
            await db.commit()


class TestTheStartRouteIsRateLimited:
    async def test_like_oauth_init_and_refused_tokens_count(self, app, routes):
        """In the route's body, not as a dependency: a refused token counts against the limit too."""
        limit = routes.oauth.WRITE_RATE_LIMIT
        assert limit == routes.shopify_install.WRITE_RATE_LIMIT
        allowed = int(limit.split("/")[0])

        refused = [await app.client.post(START) for _ in range(allowed)]
        over = await app.start()

        assert {response.status_code for response in refused} == {401}
        assert over.status_code == 429


# ---------------------------------------------------------------------------
# 4. Deep links and reloads inside the admin
# ---------------------------------------------------------------------------


class TestAPageOfTheAppOpenedInTheAdmin:
    @pytest.fixture
    def client(self, make_app, routes, network, untouched_db):
        self.network, self.db = network, untouched_db
        return make_app(routes.shopify_install, session=untouched_db)

    @pytest.mark.parametrize(
        ("path", "page"),
        [
            ("pricing", "/pricing"),
            ("pricing/recommendations", "/pricing/recommendations"),
            ("settings/billing", "/settings/billing"),
            ("competitors/launches", "/competitors/launches"),
            ("a_b-C9", "/a_b-C9"),
        ],
    )
    async def test_goes_to_the_same_page_of_the_frontend(self, client, signed, path, page):
        response = await client.get(f"{INSTALL}/{path}", params=signed(opened_in_the_admin()))

        assert response.status_code == 302, response.text
        where = target(response)
        assert (where.origin, where.path) == (FRONTEND_URL, page)
        assert where.pairs == [("embedded", "1"), ("shop", SHOP), ("host", HOST)]
        assert self.db.used == []
        assert self.network.requests == []

    @pytest.mark.parametrize(
        "path",
        [
            "/evil.example",  # .../install//evil.example
            "pricing/",
            "a//b",
            "evil.example",
            "a%5Cb",  # a backslash
            "%C3%A9t%C3%A9",  # not ASCII
            "x" * 201,
        ],
        ids=["leading-slash", "trailing-slash", "double-slash", "a-dot", "backslash", "non-ascii", "over-long"],
    )
    async def test_anything_else_goes_to_the_dashboard(self, client, signed, path):
        response = await client.get(f"{INSTALL}/{path}", params=signed(opened_in_the_admin()))

        assert response.status_code == 302, response.text
        where = target(response)
        assert (where.origin, where.path) == (FRONTEND_URL, "/dashboard")
        assert where.pairs == [("embedded", "1"), ("shop", SHOP), ("host", HOST)]

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("pricing", "pricing"),
            ("a/b/c", "a/b/c"),
            ("", None),
            ("/x", None),
            ("x/", None),
            ("..", None),
            ("a/../b", None),
            ("a/./b", None),
            ("a//b", None),
            ("a\\b", None),
            ("a b", None),
            ("a?b", None),
            ("a#b", None),
            ("a%2Fb", None),
            ("été", None),
            ("x" * 200, "x" * 200),
            ("x" * 201, None),
        ],
    )
    def test_the_pattern(self, routes, path, expected):
        assert routes.shopify_install._app_page(path) == expected

    async def test_only_an_opening_in_the_admin(self, client, signed):
        response = await client.get(f"{INSTALL}/pricing", params=signed(install_params()))

        assert (response.status_code, response.json()) == (404, {"detail": "Not Found"})
        assert self.db.used == []

    async def test_the_apps_address_with_a_slash_at_the_end_opens_the_dashboard(self, client, signed):
        """GET /shopify/install/ is the install route, not a page of the app (which has no name here)."""
        response = await client.get(f"{INSTALL}/", params=signed(opened_in_the_admin()))
        unsigned = await client.get(f"{INSTALL}/", params={**install_params(), "hmac": "0" * 64})

        assert response.status_code == 302, response.text
        where = target(response)
        assert (where.origin, where.path) == (FRONTEND_URL, "/dashboard")
        assert where.pairs == [("embedded", "1"), ("shop", SHOP), ("host", HOST)]
        assert (unsigned.status_code, unsigned.json()) == (401, {"detail": "Invalid HMAC signature"})
        assert self.db.used == []
        assert self.network.requests == []

    async def test_a_top_level_install_with_a_slash_at_the_end_starts_oauth(self, app, signed):
        """Without embedded=1 the pages route answers 404: the install route has to take this address."""
        response = await app.client.get(f"{INSTALL}/", params=signed(install_params()))

        assert response.status_code == 307, response.text
        assert holds_for(authorize_query(response.headers["location"])["state"], SHOP)

    async def test_the_same_checks_first(self, client, signed):
        unsigned = await client.get(f"{INSTALL}/pricing", params={**opened_in_the_admin(), "hmac": "0" * 64})
        stale = await client.get(f"{INSTALL}/pricing", params=signed(opened_in_the_admin(timestamp="1700000000")))
        not_a_shop = await client.get(f"{INSTALL}/pricing", params=signed(opened_in_the_admin(shop="evil.example")))

        assert (unsigned.status_code, unsigned.json()) == (401, {"detail": "Invalid HMAC signature"})
        assert (stale.status_code, stale.json()) == (401, {"detail": "Invalid or expired timestamp"})
        assert (not_a_shop.status_code, not_a_shop.json()) == (400, {"detail": "Invalid shop domain"})
        assert self.db.used == []
        assert self.network.requests == []


# ---------------------------------------------------------------------------
# 5. The callback: back into the admin when Shopify started the flow
# ---------------------------------------------------------------------------


class TestBackIntoTheAdmin:
    async def test_an_install_ends_in_the_app_inside_the_admin(self, app, db, tables):
        app.network.answer("POST", TOKEN_URL, token_response())
        state = await app.install()

        response = await app.complete(state=state, host=HOST)

        assert (response.status_code, response.headers["location"]) == (302, APP_IN_THE_ADMIN)
        [row] = await integrations(db, tables)
        assert (row.user_id, row.status, row.oauth_state) == (None, tables.IntegrationStatus.DISCONNECTED, None)
        assert decrypt(row.access_token_encrypted) == NEW_TOKEN

    async def test_the_embedded_app_is_then_offered_the_claim_of_that_install(self, app, db, tables):
        """In the admin the exchange names the integration to claim (SHOP_NOT_LINKED with its id)."""
        app.network.answer("POST", TOKEN_URL, token_response())

        await app.complete(state=await app.install(), host=HOST)

        [row] = await integrations(db, tables)
        link = (
            await importlib.import_module("services.integration.shopify_session_service")
            .ShopifySessionService(db)
            .link_for_shop(SHOP)
        )
        assert (link.state.value, link.claim_integration_id) == ("not_linked", row.id)

    async def test_a_callback_without_state_too(self, app, db, tables):
        app.network.answer("POST", TOKEN_URL, token_response())

        response = await app.complete()

        assert (response.status_code, response.headers["location"]) == (302, APP_IN_THE_ADMIN)
        [row] = await integrations(db, tables)
        assert decrypt(row.access_token_encrypted) == NEW_TOKEN

    async def test_the_merchants_own_connection_too(self, app, db, tables, people):
        app.network.answer("POST", TOKEN_URL, token_response())
        app.network.answer("POST", GRAPHQL_URL, webhook_created)
        merchants = await add_integration(
            db,
            tables,
            user_id=people.merchant.id,
            status=tables.IntegrationStatus.ERROR,
            access_token_encrypted=encrypt(OLD_TOKEN),
        )

        response = await app.complete(state=await app.install(), host=HOST)

        assert response.headers["location"] == APP_IN_THE_ADMIN
        row = await integration(db, tables, merchants)
        assert (row.status, decrypt(row.access_token_encrypted)) == (tables.IntegrationStatus.ACTIVE, NEW_TOKEN)

    async def test_a_failure_ends_there_too(self, app, db, tables):
        app.network.answer("POST", TOKEN_URL, httpx.Response(400, json={"error": "invalid_request"}))
        state = await app.install()

        response = await app.complete(state=state)

        assert (response.status_code, response.headers["location"]) == (302, APP_IN_THE_ADMIN)
        [row] = await integrations(db, tables)
        assert (row.status, row.access_token_encrypted, row.oauth_state) == (
            tables.IntegrationStatus.ERROR,
            b"pending",
            None,
        )

    async def test_a_token_kept_for_a_claim_too_and_the_app_is_offered_that_claim(self, app, db, tables, people):
        """Someone else typed the shop's name first: the token waits in a new integration nobody owns."""
        app.network.answer("POST", TOKEN_URL, token_response())
        await app.init(people.other)
        [registered] = await integrations(db, tables)
        registered_id = registered.id

        response = await app.complete(state=await app.install(), host=HOST)

        assert response.headers["location"] == APP_IN_THE_ADMIN
        [kept] = [row for row in await integrations(db, tables) if row.id != registered_id]
        assert (kept.user_id, decrypt(kept.access_token_encrypted)) == (None, NEW_TOKEN)
        assert (await integration(db, tables, registered_id)).access_token_encrypted == b"pending"
        link = (
            await importlib.import_module("services.integration.shopify_session_service")
            .ShopifySessionService(db)
            .link_for_shop(SHOP)
        )
        assert link.claim_integration_id == kept.id

    async def test_the_shop_names_the_store_never_host(self, app):
        """The Location is a fixed host and two values the server controls: a host naming another site changes nothing."""
        app.network.answer("POST", TOKEN_URL, token_response())

        response = await app.complete(shop="My-Store.MyShopify.com", host=b64(b"evil.example/store/other"))

        assert response.headers["location"] == APP_IN_THE_ADMIN

    async def test_a_prefixed_state_that_matches_nothing_is_still_refused(self, app, db, tables):
        await app.install()

        response = await app.complete(state="s.not-the-state-we-handed-out")

        assert (response.status_code, response.json()) == (400, {"detail": "Invalid OAuth state parameter"})
        assert app.network.requests == []


class TestFlowsStartedInTheApp:
    """POST /oauth/init: the targets stay, and `host` on the callback selects nothing."""

    async def test_signed_in_the_integrations_page_without_shop_or_host(self, app, db, tables, people):
        app.network.answer("POST", TOKEN_URL, token_response())
        app.network.answer("POST", GRAPHQL_URL, webhook_created)
        state = await app.init(people.merchant)
        [started] = await integrations(db, tables)
        started_id = started.id

        response = await app.complete(state=state, host=HOST, headers=signed_in(people.merchant))

        where = target(response)
        assert (where.origin, where.path) == (FRONTEND_URL, "/integrations")
        assert where.query == {"connected": "true", "integration_id": str(started_id), "platform": "shopify"}

    async def test_a_kept_token_goes_to_the_claim_page_without_shop_or_host(self, app, db, tables, people):
        app.network.answer("POST", TOKEN_URL, token_response())
        state = await app.init(people.merchant)
        [started] = await integrations(db, tables)
        started_id = started.id

        response = await app.complete(state=state, host=HOST)  # the session did not reach the callback

        where = target(response)
        assert (where.origin, where.path) == (FRONTEND_URL, "/integrations/claim")
        assert set(where.query) == {"integration_id", "platform"}
        kept = await integration(db, tables, UUID(where.query["integration_id"]))
        assert (kept.id != started_id, kept.user_id, decrypt(kept.access_token_encrypted)) == (True, None, NEW_TOKEN)

    @pytest.mark.parametrize(
        ("answer", "reason"),
        [
            pytest.param(
                httpx.Response(400, json={"error": "invalid_request", "error_description": REMOTE_WORDS}),
                "token_exchange_rejected",
                id="rejected",
            ),
            pytest.param(httpx.ReadTimeout(REMOTE_WORDS), "token_exchange_unreachable", id="unreachable"),
            pytest.param(httpx.Response(200, text=REMOTE_WORDS), "token_exchange_bad_response", id="not-json"),
            pytest.param(
                httpx.Response(200, json={"error": REMOTE_WORDS}), "token_exchange_bad_response", id="no-token"
            ),
            pytest.param(ValueError(REMOTE_WORDS), "token_exchange_bad_response", id="unexpected-exception"),
        ],
    )
    async def test_a_failure_goes_to_the_integrations_page_with_fixed_texts(self, app, people, answer, reason):
        """Every reason (a callback without a state goes into the admin, so only these flows show the page)."""
        app.network.answer("POST", TOKEN_URL, answer)
        state = await app.init(people.merchant)

        response = await app.complete(state=state, host=HOST, headers=signed_in(people.merchant))

        where = target(response)
        assert (where.origin, where.path) == (FRONTEND_URL, "/integrations")
        assert where.query == {
            "error": "oauth_failed",
            "message": FAILURE_MESSAGES[reason],
            "reason": reason,
            "platform": "shopify",
        }
        assert REMOTE_WORDS not in response.headers["location"] and CODE not in response.headers["location"]


class TestWithoutTheAppsClientId:
    """The admin address needs the client id. Without it: the targets of a flow started in the app, and one log line."""

    @pytest.fixture(autouse=True)
    def no_client_id(self, settings, monkeypatch, caplog, routes):
        monkeypatch.setattr(settings, "SHOPIFY_CLIENT_ID", "  ")
        self.caplog = caplog
        caplog.set_level(logging.WARNING, logger=routes.oauth.logger.name)

    def lines_about_it(self, routes) -> list[str]:
        return [
            record.getMessage()
            for record in self.caplog.records
            if record.name == routes.oauth.logger.name and "SHOPIFY_CLIENT_ID" in record.getMessage()
        ]

    async def test_an_install_goes_to_login_and_the_claim(self, app, db, tables, routes):
        app.network.answer("POST", TOKEN_URL, token_response())
        state = await app.install()

        response = await app.complete(state=state, host=HOST)

        [row] = await integrations(db, tables)
        where = target(response)
        assert (where.origin, where.path) == (FRONTEND_URL, "/login")
        claim = urlsplit(where.query["redirect"])
        assert (claim.path, dict(parse_qsl(claim.query))) == (
            "/integrations/claim",
            {"integration_id": str(row.id), "platform": "shopify"},
        )
        [line] = self.lines_about_it(routes)
        for secret in (state, CODE, NEW_TOKEN, CLIENT_SECRET, HOST):
            assert secret not in line

    async def test_a_failure_goes_to_the_integrations_page(self, app, routes):
        app.network.answer("POST", TOKEN_URL, httpx.Response(400, json={"error": "invalid_request"}))

        response = await app.complete(host=HOST)

        where = target(response)
        assert (where.origin, where.path, where.query["error"]) == (FRONTEND_URL, "/integrations", "oauth_failed")
        assert len(self.lines_about_it(routes)) == 1
