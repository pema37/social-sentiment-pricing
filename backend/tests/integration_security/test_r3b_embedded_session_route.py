"""
The embedded app signs in with Shopify's ID token: POST /api/v1/auth/shopify/session (review F1).

Inside the Shopify admin the app runs in an iframe: cookies are third-party there and not
reliable, and Shopify requires its ID tokens. Until 2026-12-15 the frontend sent App Bridge's
ID token as its bearer to every route, and core.deps.get_current_user, which decodes only
ActualPrice's own JWT, answered 401 to all of them. Now the frontend exchanges the ID token
here for an ActualPrice access token of the account the shop is linked to, and sends that.

What is checked, on the real routes (auth.py as main.py imports it), a real AsyncSession on
in-memory SQLite and the real get_current_user:

  * a shop is linked to an account by an integration that has an owner, holds a token and is
    not DISCONNECTED. Typing a shop's name (POST /oauth/init) links nothing, and neither does
    an integration the merchant disconnected or one whose token the uninstall revoked;
  * one account linked: a session of that account, for 300 seconds, with no refresh token and
    no cookie. None: 409, with the id of the integration that waits for a claim when there
    is one;
  * several accounts: the one whose integration holds the shop's newest token pair, as in the
    OAuth callback (since 2026-12-23, BUG-902; test_r3b_embedded_b_callback_alike.py compares
    the two). Pairs that are equally new, or that cannot be ordered: none (409), never a pick;
  * the route reads the Authorization header only: a session cookie on the request changes
    nothing, and nothing of the ID token reaches the logs;
  * it writes nothing.

ID tokens are signed here with hmac and hashlib, as test_r3b_embedded_id_token.py does.
"""

import base64
import hashlib
import hmac
import importlib
import inspect
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from jose import jwt
from slowapi.errors import RateLimitExceeded
from sqlmodel import select

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL
FRONTEND = "https://app.actualprice.test"  # conftest.FRONTEND_URL
ATTACKER_SITE = "https://evil.example"

SESSION = "/api/v1/auth/shopify/session"
ME = "/api/v1/auth/me"

CLIENT_ID = "test-client-id"  # conftest.CLIENT_ID
CLIENT_SECRET = "test-client-secret-for-hmac"  # conftest.CLIENT_SECRET
SHOP = "cool-store.myshopify.com"

# What only the ID token holds: none of it may reach a log or an answer.
SHOPIFY_USER = "73410295550001"
SHOPIFY_SESSION = "aaea182f2732d44c23057c0fea584021a4485b2bd25d3eb7fd349313ad24c685"
TOKEN_ID = "f8912129-1af6-4cad-9ca3-76b0f7621087"

SESSION_SECONDS = 300
ROUTE_LOGGER = "api.v1.routes.auth_shopify"

INVALID = {
    "message": "The Shopify session could not be verified. Reload the app from your Shopify admin.",
    "error_code": "SHOPIFY_SESSION_INVALID",
}
UNAVAILABLE = {
    "message": "Sign-in from the Shopify admin is not available right now. Please try again later.",
    "error_code": "SHOPIFY_SESSION_UNAVAILABLE",
}
AMBIGUOUS = {
    "message": (
        "This shop is connected to more than one ActualPrice account. "
        "In the account you want to use, disconnect it and connect it again, or contact support."
    ),
    "error_code": "SHOP_LINK_AMBIGUOUS",
}
INACTIVE = {"message": "This account has been deactivated. Please contact support.", "error_code": "ACCOUNT_INACTIVE"}
ADMIN_ACCOUNT = {
    "message": (
        "This store is connected to an ActualPrice administrator account, which cannot be used "
        "inside Shopify. Connect the store to another account."
    ),
    "error_code": "ADMIN_ACCOUNT",
}
NOT_LINKED_MESSAGE = (
    "This shop is not connected to an ActualPrice account yet. Sign in or create an account to connect it."
)


def not_linked(claim_integration_id=None) -> dict:
    return {
        "message": NOT_LINKED_MESSAGE,
        "error_code": "SHOP_NOT_LINKED",
        "claim_integration_id": None if claim_integration_id is None else str(claim_integration_id),
    }


# ---------------------------------------------------------------------------
# ID tokens, as Shopify makes them
# ---------------------------------------------------------------------------


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def id_token(shop: str = SHOP, *, secret: str = CLIENT_SECRET, alg: str = "HS256", **changes) -> str:
    """An ID token for `shop`, issued now and good for a minute; `changes` replace claims."""
    now = int(time.time())
    claims = {
        "iss": f"https://{shop}/admin",
        "dest": f"https://{shop}",
        "aud": CLIENT_ID,
        "sub": SHOPIFY_USER,
        "exp": now + 60,
        "nbf": now - 1,
        "iat": now - 1,
        "jti": TOKEN_ID,
        "sid": SHOPIFY_SESSION,
        **changes,
    }
    header = {"alg": alg, "typ": "JWT"}
    signing_input = f"{b64(json.dumps(header).encode())}.{b64(json.dumps(claims).encode())}"
    signature = hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{b64(signature)}"


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# The application
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def auth_routes(real_application_modules):
    """api/v1/routes/auth.py, imported the way main.py imports it: its router carries the route."""
    return importlib.import_module("api.v1.routes.auth")


@pytest_asyncio.fixture
async def site(auth_routes, session_factory, settings, monkeypatch):
    """
    The auth routes behind main.py's handler for HTTPException (the error body the frontend
    reads) and the rate limiter. `site.browser()` is a new client with its own address, so
    that no test meets the rate limit of another.
    """
    monkeypatch.setattr(settings, "CORS_ORIGINS", FRONTEND)
    rate_limit = importlib.import_module("core.rate_limit")
    handlers = importlib.import_module("core.exception_handlers")
    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.add_exception_handler(HTTPException, handlers.http_exception_handler)
    app.include_router(auth_routes.router, prefix="/api/v1")

    async def _get_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[auth_routes.get_session] = _get_session
    clients = []
    addresses = iter(range(1, 255))

    def browser(**headers) -> httpx.AsyncClient:
        headers = {"X-Forwarded-For": f"203.0.113.{next(addresses)}", **headers}
        client = _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND, headers=headers
        )
        clients.append(client)
        return client

    rate_limit.limiter.reset()
    yield SimpleNamespace(app=app, browser=browser)
    for client in clients:
        await client.aclose()
    rate_limit.limiter.reset()


@pytest_asyncio.fixture
async def people(db, tables):
    """The merchant who owns the shop, another merchant, and an account that was deactivated."""

    async def account(name, active=True, role="USER"):
        user = tables.User(email=f"{name}@example.com", hashed_password="not-used-here", is_active=active, role=role)
        db.add(user)
        await db.commit()
        return SimpleNamespace(id=user.id, email=user.email)

    return SimpleNamespace(
        merchant=await account("merchant"),
        other=await account("other.merchant"),
        inactive=await account("deactivated", active=False),
        admin=await account("admin", role="ADMIN"),
    )


@pytest.fixture(scope="module")
def held_token(real_application_modules) -> bytes:
    """What integrations.access_token_encrypted holds after a completed code exchange."""
    return importlib.import_module("core.encryption").encrypt_token("shpat_the_merchants_offline_token")


@pytest.fixture
def connect(db, tables, held_token):
    """
    connect(owner, ...) stores an integration and returns its id (owner None: nobody owns it).
    `expires`: when the access token of an expiring pair does; a token that does not expire
    without it.
    """

    async def store(
        owner,
        *,
        store_url: str = SHOP,
        status: str = "ACTIVE",
        token: bytes | None = None,
        platform: str = "SHOPIFY",
        changed: datetime | None = None,
        expires: datetime | None = None,
    ) -> UUID:
        owner_id = owner if isinstance(owner, UUID) or owner is None else owner.id
        row = tables.Integration(
            user_id=owner_id,
            platform=tables.EcommercePlatform[platform],
            store_url=store_url,
            status=tables.IntegrationStatus[status],
            access_token_encrypted=held_token if token is None else token,
            refresh_token_encrypted=None if expires is None else held_token,
            token_expires_at=expires,
        )
        if changed is not None:
            row.created_at = row.updated_at = changed
        db.add(row)
        await db.commit()
        return row.id

    return store


def detail(response) -> dict:
    """The structured error of an answer: `detail`, which main.py's handler repeats as `error`."""
    body = response.json()
    assert body["error"] == body["detail"], body
    assert body["status_code"] == response.status_code
    return body["detail"]


def access_claims(settings, token: str) -> dict:
    """The claims of an ActualPrice access token, its signature and expiry checked."""
    return jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.ALGORITHM])


async def everything_stored(db, tables) -> list[tuple]:
    db.expire_all()
    rows = (await db.execute(select(tables.Integration))).scalars().all()
    users = (await db.execute(select(tables.User))).scalars().all()
    return sorted(
        [
            (str(r.id), str(r.user_id), r.store_url, r.status, bytes(r.access_token_encrypted), r.updated_at)
            for r in rows
        ]
    ) + sorted((str(u.id), u.email, u.is_active, u.role, u.updated_at) for u in users)


def minutes_ago(minutes: int) -> datetime:
    return datetime.now(UTC) - timedelta(minutes=minutes)


def in_minutes(minutes: int) -> datetime:
    return datetime.now(UTC) + timedelta(minutes=minutes)


# ---------------------------------------------------------------------------
# A shop linked to one account
# ---------------------------------------------------------------------------


class TestALinkedShop:
    async def test_the_session_is_the_owners(self, site, people, connect):
        """The bug: nothing verified the ID token, so the embedded app got 401 everywhere."""
        integration_id = await connect(people.merchant)
        browser = site.browser()

        response = await browser.post(SESSION, headers=bearer(id_token()))

        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {
            "access_token",
            "token_type",
            "expires_in",
            "shop",
            "integration_id",
            "integration_status",
            "needs_reconnect",
            "claim_integration_id",
        }
        access_token = body.pop("access_token")
        assert body == {
            "token_type": "bearer",
            "expires_in": SESSION_SECONDS,
            "shop": SHOP,
            "integration_id": str(integration_id),
            "integration_status": "active",
            "needs_reconnect": False,
            "claim_integration_id": None,
        }
        me = await site.browser().get(ME, headers=bearer(access_token))
        assert (me.status_code, me.json()["email"]) == (200, people.merchant.email)

    async def test_the_access_token_lives_300_seconds_and_says_where_it_came_from(
        self, site, people, connect, settings
    ):
        await connect(people.merchant)
        before = int(time.time())

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        after = int(time.time())
        claims = access_claims(settings, response.json()["access_token"])
        assert set(claims) == {"sub", "role", "iat", "jti", "src", "shop", "suid", "exp", "type"}
        assert claims["sub"] == str(people.merchant.id)
        assert claims["role"] == "USER"
        assert claims["type"] == "access"
        assert (claims["src"], claims["shop"], claims["suid"]) == ("shopify", SHOP, SHOPIFY_USER)
        assert isinstance(claims["iat"], int) and before <= claims["iat"] <= after
        # exp is taken from the clock during the request, in whole seconds.
        assert before + SESSION_SECONDS <= claims["exp"] <= after + SESSION_SECONDS
        assert isinstance(claims["jti"], str) and len(claims["jti"]) >= 16

    async def test_the_lifetime_is_a_constant_of_the_route(self, real_application_modules):
        route = importlib.import_module("api.v1.routes.auth_shopify")

        assert route.SESSION_TOKEN_SECONDS == SESSION_SECONDS
        assert route.SESSION_RATE_LIMIT == "60/minute"

    async def test_each_session_gets_a_token_of_its_own(self, site, people, connect, settings):
        await connect(people.merchant)
        token = id_token()

        first = await site.browser().post(SESSION, headers=bearer(token))
        second = await site.browser().post(SESSION, headers=bearer(token))

        tokens = [first.json()["access_token"], second.json()["access_token"]]
        assert tokens[0] != tokens[1]
        assert access_claims(settings, tokens[0])["jti"] != access_claims(settings, tokens[1])["jti"]

    async def test_an_id_token_without_a_user_gives_a_token_without_one(self, site, people, connect, settings):
        await connect(people.merchant)

        response = await site.browser().post(SESSION, headers=bearer(id_token(sub=None)))

        assert response.status_code == 200, response.text
        assert "suid" not in access_claims(settings, response.json()["access_token"])

    async def test_no_refresh_token_and_no_cookie(self, site, people, connect):
        await connect(people.merchant)
        browser = site.browser(Origin=FRONTEND)

        response = await browser.post(SESSION, headers=bearer(id_token()))

        assert response.status_code == 200, response.text
        assert "refresh_token" not in response.json()
        assert response.headers.get_list("set-cookie") == []
        assert dict(browser.cookies) == {}

    async def test_the_answer_is_not_to_be_stored(self, site, people, connect):
        """It carries a credential."""
        await connect(people.merchant)

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert response.headers["cache-control"] == "no-store"

    async def test_an_integration_in_error_asks_for_a_reconnect(self, site, people, connect):
        """The store refused the stored token: the merchant gets in, and is told to reconnect."""
        integration_id = await connect(people.merchant, status="ERROR")

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["integration_id"], body["integration_status"], body["needs_reconnect"]) == (
            str(integration_id),
            "error",
            True,
        )

    async def test_a_paused_integration_is_a_link(self, site, people, connect):
        integration_id = await connect(people.merchant, status="PAUSED")

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["integration_id"], body["integration_status"], body["needs_reconnect"]) == (
            str(integration_id),
            "paused",
            False,
        )

    @pytest.mark.parametrize(
        "store_url",
        [
            SHOP,
            f"https://{SHOP}",
            f"https://{SHOP}/",
            f"http://{SHOP}",
            "cool-store",
            "https://cool-store",
            f"  {SHOP}  ",
            "HTTPS://Cool-Store.MyShopify.com",
            f"{SHOP}//",
        ],
        ids=[
            "host",
            "https",
            "trailing-slash",
            "http",
            "bare-name",
            "https-bare-name",
            "spaces",
            "other-case",
            "two-slashes",
        ],
    )
    async def test_every_way_the_shop_was_written_down(self, site, people, connect, store_url):
        """store_url is what the merchant typed for a connection started in the app."""
        integration_id = await connect(people.merchant, store_url=store_url)

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert response.status_code == 200, response.text
        assert response.json()["integration_id"] == str(integration_id)

    async def test_the_scheme_of_the_header_in_any_case(self, site, people, connect):
        await connect(people.merchant)

        for scheme in ("bearer", "BEARER", "Bearer"):
            response = await site.browser().post(SESSION, headers={"Authorization": f"{scheme} {id_token()}"})
            assert response.status_code == 200, response.text

    async def test_a_body_is_not_read(self, site, people, connect):
        await connect(people.merchant)

        response = await site.browser().post(
            SESSION, headers=bearer(id_token()), json={"shop": "victim-store.myshopify.com", "user_id": str(uuid4())}
        )

        assert (response.status_code, response.json()["shop"]) == (200, SHOP)

    async def test_the_active_integration_of_several(self, site, people, connect):
        """The owner has the shop twice: the ACTIVE one, even when another changed later."""
        active = await connect(people.merchant, changed=minutes_ago(60))
        await connect(people.merchant, status="ERROR", store_url=f"https://{SHOP}", changed=minutes_ago(1))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        body = response.json()
        assert (body["integration_id"], body["integration_status"], body["needs_reconnect"]) == (
            str(active),
            "active",
            False,
        )

    async def test_without_an_active_one_the_most_recently_updated(self, site, people, connect):
        await connect(people.merchant, status="PAUSED", changed=minutes_ago(60))
        latest = await connect(people.merchant, status="ERROR", store_url="cool-store", changed=minutes_ago(1))
        await connect(people.merchant, status="PAUSED", changed=minutes_ago(30))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        body = response.json()
        assert (body["integration_id"], body["integration_status"], body["needs_reconnect"]) == (
            str(latest),
            "error",
            True,
        )

    async def test_of_two_active_ones_the_most_recently_updated(self, site, people, connect):
        await connect(people.merchant, changed=minutes_ago(60))
        latest = await connect(people.merchant, store_url=f"https://{SHOP}", changed=minutes_ago(1))
        await connect(people.merchant, store_url="cool-store", changed=minutes_ago(30))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert response.json()["integration_id"] == str(latest)

    async def test_integrations_that_link_nothing_are_not_the_answer(self, site, people, connect):
        """Newer, and of the same owner: one disconnected, one that never held a token."""
        linked = await connect(people.merchant, status="ERROR", changed=minutes_ago(60))
        await connect(people.merchant, status="DISCONNECTED", changed=minutes_ago(2))
        await connect(people.merchant, token=b"pending", changed=minutes_ago(1))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, response.json()["integration_id"]) == (200, str(linked))

    async def test_an_install_waiting_for_a_claim_is_named_too(self, site, people, connect):
        """The shop is linked, and a later OAuth left a token nobody owns: the frontend can offer the claim."""
        linked = await connect(people.merchant)
        waiting = await connect(None, status="DISCONNECTED")

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        body = response.json()
        assert (response.status_code, body["integration_id"], body["claim_integration_id"]) == (
            200,
            str(linked),
            str(waiting),
        )

    async def test_other_shops_of_the_account_do_not_matter(self, site, people, connect):
        """The account holds two stores: the session names the integration of the shop in the token."""
        await connect(people.merchant, store_url="second-store.myshopify.com")
        this_shop = await connect(people.merchant)

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.json()["shop"], response.json()["integration_id"]) == (SHOP, str(this_shop))


# ---------------------------------------------------------------------------
# A shop no account is linked to
# ---------------------------------------------------------------------------


class TestAShopThatIsNotLinked:
    async def test_a_shop_nobody_connected(self, site, people, connect):
        await connect(people.merchant, store_url="second-store.myshopify.com")

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, not_linked())

    async def test_an_integration_the_merchant_disconnected(self, site, people, connect):
        """Owned, and it still holds the token: the merchant took the link away."""
        await connect(people.merchant, status="DISCONNECTED")

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, not_linked())

    @pytest.mark.parametrize("placeholder", [b"pending", b"revoked", b""], ids=["pending", "revoked", "empty"])
    @pytest.mark.parametrize("status", ["ACTIVE", "ERROR", "PAUSED", "DISCONNECTED"])
    async def test_an_integration_that_holds_no_token(self, site, people, connect, placeholder, status):
        """
        POST /oauth/init stores one for any shop name anyone signed in types ("pending"), and
        the uninstall webhook empties the token ("revoked"): neither shows that the owner can
        act for the shop, whatever status the row carries.
        """
        await connect(people.other, token=placeholder, status=status)

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, not_linked())

    async def test_an_install_nobody_claimed_yet_is_named(self, site, people, connect):
        """What the OAuth callback keeps for a claim: nobody owns it, and it holds the token."""
        waiting = await connect(None, status="DISCONNECTED")

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, not_linked(waiting))

    async def test_of_several_waiting_the_newest(self, site, people, connect):
        await connect(None, status="DISCONNECTED", changed=minutes_ago(60))
        newest = await connect(None, status="DISCONNECTED", store_url=f"https://{SHOP}", changed=minutes_ago(1))
        await connect(None, status="DISCONNECTED", changed=minutes_ago(30))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert detail(response) == not_linked(newest)

    @pytest.mark.parametrize("placeholder", [b"pending", b"revoked", b""], ids=["pending", "revoked", "empty"])
    async def test_an_unowned_integration_without_a_token_cannot_be_claimed(self, site, connect, placeholder):
        """The install route's stub, before the code exchange: POST /{id}/claim refuses it too."""
        await connect(None, status="DISCONNECTED", token=placeholder)

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert detail(response) == not_linked()

    async def test_a_started_connection_does_not_hide_the_install_to_claim(self, site, people, connect):
        """Somebody typed the shop's name; the merchant's own install waits for a claim."""
        await connect(people.other, token=b"pending", status="DISCONNECTED", changed=minutes_ago(1))
        waiting = await connect(None, status="DISCONNECTED", changed=minutes_ago(5))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, not_linked(waiting))

    @pytest.mark.parametrize(
        "store_url",
        [
            "cool-store-2.myshopify.com",
            "cool-stor.myshopify.com",
            "xcool-store.myshopify.com",
            "https://cool-store-2.myshopify.com",
            "cool-store2",
            "cool-store.example.com",
            "https://cool-store.myshopify.com.evil.example",
            f"https://{SHOP}/admin",
            f"https://{SHOP}:8443",
            f"https://user@{SHOP}",
            "https://evil.example/cool-store.myshopify.com",
            "cool-store.myshopify.com.evil.example",
            "",
        ],
    )
    async def test_an_address_that_is_not_this_shop(self, site, people, connect, store_url):
        """Another shop whose name starts the same, and values that name no shop at all."""
        await connect(people.other, store_url=store_url)
        await connect(None, store_url=store_url, status="DISCONNECTED")

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, not_linked())

    async def test_a_woocommerce_store_at_the_same_address(self, site, people, connect):
        await connect(people.other, platform="WOOCOMMERCE")
        await connect(None, platform="WOOCOMMERCE", status="DISCONNECTED")

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, not_linked())

    async def test_an_owner_who_no_longer_exists(self, site, connect):
        """The foreign key removes such a row in Postgres; SQLite keeps it."""
        await connect(uuid4())

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, not_linked())

    async def test_no_account_is_made_and_none_is_found_by_e_mail(self, site, people, connect, db, tables):
        """An ID token names a shop and a Shopify user, never an ActualPrice account."""
        await connect(people.merchant, store_url="second-store.myshopify.com")
        before = await everything_stored(db, tables)

        response = await site.browser().post(
            SESSION, headers=bearer(id_token(email=people.merchant.email, sub=str(people.merchant.id)))
        )

        assert (response.status_code, detail(response)) == (409, not_linked())
        assert await everything_stored(db, tables) == before


# ---------------------------------------------------------------------------
# A shop linked to more than one account
# ---------------------------------------------------------------------------


class TestAShopLinkedToTwoAccounts:
    """
    Nothing tells which connection is the current one: the tokens do not expire (connect()
    without `expires`), or the pairs are equally new.
    """

    async def test_no_session_and_no_pick(self, site, people, connect, caplog):
        """Each of them completed OAuth for the shop, and an account can hold other stores."""
        caplog.set_level(logging.DEBUG)
        first = await connect(people.merchant, changed=minutes_ago(60))
        second = await connect(people.other, store_url=f"https://{SHOP}", changed=minutes_ago(1))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, AMBIGUOUS)
        assert "access_token" not in response.text
        warnings = [r for r in caplog.records if r.name == ROUTE_LOGGER and r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert str(first) in warnings[0].getMessage() and str(second) in warnings[0].getMessage()
        assert SHOP in warnings[0].getMessage()

    @pytest.mark.parametrize("other_status", ["ERROR", "PAUSED", "ACTIVE"])
    async def test_whatever_state_the_second_link_is_in(self, site, people, connect, other_status):
        await connect(people.merchant)
        await connect(people.other, status=other_status)

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, AMBIGUOUS)

    async def test_an_inactive_second_owner_is_still_a_second_owner(self, site, people, connect):
        await connect(people.merchant)
        await connect(people.inactive)

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, AMBIGUOUS)

    async def test_a_second_account_that_only_started_a_connection_is_no_second_owner(self, site, people, connect):
        """Otherwise anyone signed in could lock a merchant out of the embedded app by typing the shop's name."""
        linked = await connect(people.merchant)
        await connect(people.other, token=b"pending", status="DISCONNECTED")

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, response.json()["integration_id"]) == (200, str(linked))

    @pytest.mark.parametrize("other_status", ["ACTIVE", "ERROR", "PAUSED", "DISCONNECTED"])
    async def test_equally_new_pairs(self, site, people, connect, other_status):
        expires = in_minutes(40)
        await connect(people.merchant, expires=expires)
        await connect(people.other, status=other_status, expires=expires)

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, AMBIGUOUS)

    async def test_a_disconnected_connection_that_may_be_the_later_one(self, site, people, connect, caplog):
        """
        Two tokens that do not expire, one of them in a connection its owner disconnected. The
        shop may have been connected to that account last: the callback gives the shop's token
        to neither account then. The log names both integrations.
        """
        caplog.set_level(logging.DEBUG)
        disconnected = await connect(people.other, status="DISCONNECTED", changed=minutes_ago(60))
        linked = await connect(people.merchant, changed=minutes_ago(1))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, AMBIGUOUS)
        [warning] = [r for r in caplog.records if r.name == ROUTE_LOGGER and r.levelno == logging.WARNING]
        assert str(linked) in warning.getMessage() and str(disconnected) in warning.getMessage()

    async def test_the_log_names_only_the_integrations_in_question(self, site, people, connect, caplog):
        """A third account's connection holds an older pair: disconnecting that one would settle nothing."""
        caplog.set_level(logging.DEBUG)
        expires = in_minutes(40)
        first = await connect(people.merchant, expires=expires)
        second = await connect(people.other, expires=expires)
        stale = await connect(people.admin, expires=in_minutes(10))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, AMBIGUOUS)
        [warning] = [r for r in caplog.records if r.name == ROUTE_LOGGER and r.levelno == logging.WARNING]
        named = {integration for integration in (first, second, stale) if str(integration) in warning.getMessage()}
        assert named == {first, second}


class TestAStaleSecondLink:
    """
    Shopify keeps one current token pair per app and shop: each connection that completes
    retires the pair before it. A second account's link that holds an older pair is stale, for
    example a former employee's connection from before the merchant's own. Until 2026-12-23 any
    second link made the answer ambiguous and kept the merchant out of the embedded app.
    """

    @pytest.mark.parametrize("stale_status", ["ACTIVE", "ERROR", "PAUSED", "DISCONNECTED"])
    @pytest.mark.parametrize("older", [10, -20, None], ids=["not-expired-yet", "expired", "does-not-expire"])
    async def test_the_account_with_the_newer_pair_is_signed_in(
        self, site, people, connect, settings, stale_status, older
    ):
        """Whatever the status of the stale one, and however recently its owner edited it."""
        current = await connect(people.merchant, expires=in_minutes(40), changed=minutes_ago(60))
        await connect(
            people.other,
            store_url="cool-store",
            status=stale_status,
            expires=None if older is None else in_minutes(older),
            changed=minutes_ago(1),
        )

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["integration_id"] == str(current)
        assert access_claims(settings, body["access_token"])["sub"] == str(people.merchant.id)

    @pytest.mark.parametrize(("status", "needs_reconnect"), [("ERROR", True), ("PAUSED", False)])
    async def test_an_active_stale_link_does_not_come_first(self, site, people, connect, status, needs_reconnect):
        """The pair decides, not the status: the store may have refused the newer pair since."""
        await connect(people.other, status="ACTIVE", expires=in_minutes(10))
        current = await connect(people.merchant, status=status, expires=in_minutes(40))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["integration_id"], body["integration_status"], body["needs_reconnect"]) == (
            str(current),
            status.lower(),
            needs_reconnect,
        )

    async def test_the_later_connection_whoever_made_it(self, site, people, connect, settings):
        """The rule is the pair, not the account: here the other account connected the shop last."""
        await connect(people.merchant, expires=in_minutes(10), changed=minutes_ago(1))
        current = await connect(people.other, expires=in_minutes(40), changed=minutes_ago(60))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert response.status_code == 200, response.text
        assert response.json()["integration_id"] == str(current)
        assert access_claims(settings, response.json()["access_token"])["sub"] == str(people.other.id)

    async def test_the_newest_of_three(self, site, people, connect):
        await connect(people.other, expires=in_minutes(20))
        current = await connect(people.merchant, expires=in_minutes(40))
        await connect(people.inactive, expires=in_minutes(30))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, response.json()["integration_id"]) == (200, str(current))

    @pytest.mark.parametrize("active_one", [10, 40], ids=["with-an-older-pair", "with-the-same-pair"])
    async def test_the_integrations_of_one_account_do_not_compete(self, site, people, connect, settings, active_one):
        """
        The merchant has the shop twice and holds the newest pair, in one of the two or in both
        (the token manager shares it among an account's own). The ACTIVE one is named, as before.
        """
        now = datetime.now(UTC)
        named = await connect(people.merchant, expires=now + timedelta(minutes=active_one))
        await connect(people.other, expires=now + timedelta(minutes=20))
        await connect(people.merchant, status="ERROR", store_url="cool-store", expires=now + timedelta(minutes=40))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert response.status_code == 200, response.text
        assert response.json()["integration_id"] == str(named)
        assert access_claims(settings, response.json()["access_token"])["sub"] == str(people.merchant.id)

    @pytest.mark.parametrize("waiting_status", ["DISCONNECTED", "ACTIVE"])
    @pytest.mark.parametrize("newer_by", [15, 0, None], ids=["newer", "equally-new", "does-not-expire"])
    async def test_an_integration_nobody_owns_never_counts(self, site, people, connect, waiting_status, newer_by):
        """It waits for a claim, whatever its pair; until 2026-03-22 such rows were stored ACTIVE."""
        expires = in_minutes(40)
        linked = await connect(people.merchant, expires=expires)
        waiting = await connect(
            None,
            status=waiting_status,
            expires=None if newer_by is None else expires + timedelta(minutes=newer_by),
        )

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["integration_id"], body["claim_integration_id"]) == (str(linked), str(waiting))


class TestTheNewestPairInADisconnectedConnection:
    """
    The account that connected the shop last disconnected it, and the only link left is older.
    A DISCONNECTED integration is no link, and the older one is stale: no account is linked.
    The callback decides the same: it gives the shop's next token to neither account without
    that account's signed-in browser, and keeps it for a claim. The app is told that the shop
    is not linked, starts the connection, and is then offered that claim. Until 2026-12-23 the
    account of the stale link was signed in.
    """

    @pytest.mark.parametrize("stale_status", ["ACTIVE", "ERROR", "PAUSED"])
    @pytest.mark.parametrize("older", [10, -20, None], ids=["not-expired-yet", "expired", "does-not-expire"])
    async def test_links_no_account(self, site, people, connect, stale_status, older):
        await connect(people.merchant, status="DISCONNECTED", expires=in_minutes(40), changed=minutes_ago(60))
        await connect(
            people.other,
            store_url="cool-store",
            status=stale_status,
            expires=None if older is None else in_minutes(older),
            changed=minutes_ago(1),
        )

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, not_linked())

    async def test_the_install_that_waits_for_a_claim_is_named(self, site, people, connect):
        await connect(people.merchant, status="DISCONNECTED", expires=in_minutes(20))
        await connect(people.other, expires=in_minutes(10))
        waiting = await connect(None, status="DISCONNECTED", expires=in_minutes(59))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, not_linked(waiting))

    async def test_two_stale_links_are_not_ambiguous(self, site, people, connect):
        """Which of the two is the later one does not matter: both are older than the shop's newest pair."""
        expires = in_minutes(10)
        await connect(people.merchant, expires=expires)
        await connect(people.other, expires=expires)
        await connect(people.inactive, status="DISCONNECTED", expires=in_minutes(40))

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (409, not_linked())


# ---------------------------------------------------------------------------
# The linked account
# ---------------------------------------------------------------------------


class TestAnAdministratorsAccount:
    """
    Until 2026-12-23 the exchange gave the role of the linked account, whatever it was: every
    member of the staff of a shop linked to an ADMIN account got the admin routes.
    """

    async def test_gets_no_session(self, site, people, connect, caplog):
        await connect(people.admin)
        caplog.set_level(logging.INFO, logger=ROUTE_LOGGER)

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (403, ADMIN_ACCOUNT)
        assert "access_token" not in response.text
        assert [(r.levelname, r.getMessage()) for r in caplog.records if r.name == ROUTE_LOGGER] == [
            (
                "WARNING",
                f"shopify session refused: the account linked to shop {SHOP} is an administrator's "
                f"(user {people.admin.id})",
            )
        ]

    async def test_a_deactivated_administrator_is_told_so(self, site, people, connect, db, tables):
        """The account is inactive first: an administrator's account that is off is only that."""
        admin = await db.get(tables.User, people.admin.id)
        admin.is_active = False
        await db.commit()
        await connect(people.admin)

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (403, INACTIVE)


class TestADeactivatedAccount:
    async def test_gets_no_session(self, site, people, connect):
        await connect(people.inactive)

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (403, INACTIVE)
        assert "access_token" not in response.text


# ---------------------------------------------------------------------------
# The ID token
# ---------------------------------------------------------------------------


class TestTheIdToken:
    @pytest.mark.parametrize(
        "headers",
        [
            {},
            {"Authorization": ""},
            {"Authorization": "Bearer"},
            {"Authorization": "Bearer "},
            {"Authorization": "Basic bWVyY2hhbnQ6cGFzc3dvcmQ="},
            {"Authorization": "Token abc"},
            {"X-Shopify-Id-Token": "abc"},
        ],
        ids=["none", "empty", "scheme-only", "empty-token", "basic", "another-scheme", "another-header"],
    )
    async def test_without_a_bearer_token(self, site, people, connect, sqlite, headers):
        await connect(people.merchant)
        sqlite.statements.clear()

        response = await site.browser().post(SESSION, headers=headers)

        assert (response.status_code, detail(response)) == (401, INVALID)
        assert response.headers["www-authenticate"] == "Bearer"
        assert sqlite.statements == []

    async def test_the_token_without_its_scheme(self, site, people, connect):
        await connect(people.merchant)

        response = await site.browser().post(SESSION, headers={"Authorization": id_token()})

        assert (response.status_code, detail(response)) == (401, INVALID)

    @pytest.mark.parametrize(
        ("token", "reason"),
        [
            (lambda: id_token(secret="another-apps-client-secret"), "signature"),
            (lambda: id_token(exp=int(time.time()) - 60, nbf=int(time.time()) - 120), "expired"),
            (lambda: id_token(nbf=int(time.time()) + 60), "not_yet_valid"),
            (lambda: id_token(aud="another-apps-client-id"), "audience"),
            (lambda: id_token(alg="none"), "algorithm"),
            (lambda: id_token(alg="HS512"), "algorithm"),
            (lambda: id_token(dest="https://cool-store.example.com"), "destination"),
            (lambda: id_token(iss="https://victim-store.myshopify.com/admin"), "issuer"),
            (lambda: "not-a-jwt", "malformed"),
            (lambda: "a" * 5000, "oversized"),
        ],
        ids=[
            "another-secret",
            "expired",
            "not-yet-valid",
            "another-app",
            "alg-none",
            "another-hmac",
            "not-a-shop",
            "another-issuer",
            "not-a-jwt",
            "oversized",
        ],
    )
    async def test_a_token_that_fails_verification(self, site, people, connect, sqlite, caplog, token, reason):
        """One answer for all of them; the reason is a word in the log."""
        caplog.set_level(logging.DEBUG)
        await connect(people.merchant)
        sqlite.statements.clear()
        presented = token()

        response = await site.browser().post(SESSION, headers=bearer(presented))

        assert (response.status_code, detail(response)) == (401, INVALID)
        assert response.headers["www-authenticate"] == "Bearer"
        assert sqlite.statements == []
        lines = [r for r in caplog.records if r.name == ROUTE_LOGGER]
        assert [(r.levelno, reason in r.getMessage()) for r in lines] == [(logging.WARNING, True)]
        assert presented not in caplog.text and SHOP not in lines[0].getMessage()

    async def test_an_actualprice_token_is_not_an_id_token(self, site, people, connect):
        """Signed with the JWT secret, not with the client secret."""
        await connect(people.merchant)
        own = importlib.import_module("core.security").create_access_token({"sub": str(people.merchant.id)})

        response = await site.browser().post(SESSION, headers=bearer(own))

        assert (response.status_code, detail(response)) == (401, INVALID)

    async def test_a_token_for_another_shop_gets_that_shops_answer(self, site, people, connect):
        """The shop comes from the signed token and from nowhere else."""
        await connect(people.merchant)

        response = await site.browser().post(SESSION, headers=bearer(id_token("another-store.myshopify.com")))

        assert (response.status_code, detail(response)) == (409, not_linked())

    async def test_only_post(self, site):
        response = await site.browser().get(SESSION, headers=bearer(id_token()))

        assert response.status_code == 405


class TestASessionCookieOnTheRequest:
    """Cookies are not read: in the admin iframe they are another site's, when they arrive at all."""

    async def test_does_not_sign_anyone_in(self, site, people, connect):
        await connect(people.merchant)
        own = importlib.import_module("core.security").create_access_token({"sub": str(people.merchant.id)})

        response = await site.browser().post(SESSION, headers={"Cookie": f"ssp_access_token={own}"})

        assert (response.status_code, detail(response)) == (401, INVALID)

    async def test_does_not_change_whose_session_it_is(self, site, people, connect, settings):
        """The browser is signed in to another account on the standalone site."""
        integration_id = await connect(people.merchant)
        others = importlib.import_module("core.security").create_access_token({"sub": str(people.other.id)})

        response = await site.browser().post(
            SESSION, headers={**bearer(id_token()), "Cookie": f"ssp_access_token={others}"}
        )

        assert response.status_code == 200, response.text
        assert response.json()["integration_id"] == str(integration_id)
        assert access_claims(settings, response.json()["access_token"])["sub"] == str(people.merchant.id)

    async def test_does_not_stand_in_for_a_link(self, site, people, connect):
        """Signed in to the standalone site as the merchant, but the shop is not linked."""
        await connect(people.merchant, store_url="second-store.myshopify.com")
        own = importlib.import_module("core.security").create_access_token({"sub": str(people.merchant.id)})

        response = await site.browser().post(
            SESSION, headers={**bearer(id_token()), "Cookie": f"ssp_access_token={own}"}
        )

        assert (response.status_code, detail(response)) == (409, not_linked())

    @pytest.mark.parametrize("origin", [FRONTEND, ATTACKER_SITE, None], ids=["frontend", "another-site", "none"])
    async def test_the_origin_is_not_what_authenticates(self, site, people, connect, origin):
        """A page can only send an ID token it holds, and App Bridge hands one to the app's own frame only."""
        await connect(people.merchant)
        headers = bearer(id_token()) if origin is None else {**bearer(id_token()), "Origin": origin}

        response = await site.browser().post(SESSION, headers=headers)

        assert response.status_code == 200, response.text


# ---------------------------------------------------------------------------
# What it leaves behind
# ---------------------------------------------------------------------------


class TestNothingIsWritten:
    async def test_a_granted_session_only_reads(self, site, people, connect, db, tables, sqlite):
        """The stale link of another account is left as it is, too."""
        await connect(people.merchant, expires=in_minutes(40))
        await connect(people.other, expires=in_minutes(10))
        await connect(None, status="DISCONNECTED")
        before = await everything_stored(db, tables)
        sqlite.statements.clear()

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert response.status_code == 200, response.text
        statements = [statement.lstrip().split(None, 1)[0].upper() for statement in sqlite.statements]
        assert statements and set(statements) <= {"SELECT", "BEGIN", "ROLLBACK"}
        assert await everything_stored(db, tables) == before

    @pytest.mark.parametrize("case", ["not-linked", "ambiguous", "inactive"])
    async def test_a_refusal_only_reads(self, site, people, connect, db, tables, sqlite, case):
        if case == "ambiguous":
            await connect(people.merchant)
            await connect(people.other)
        elif case == "inactive":
            await connect(people.inactive)
        else:
            await connect(None, status="DISCONNECTED")
        before = await everything_stored(db, tables)
        sqlite.statements.clear()

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert response.status_code in (403, 409)
        statements = [statement.lstrip().split(None, 1)[0].upper() for statement in sqlite.statements]
        assert statements and set(statements) <= {"SELECT", "BEGIN", "ROLLBACK"}
        assert await everything_stored(db, tables) == before

    async def test_the_integrations_of_other_shops_are_not_read(self, site, people, connect, sqlite):
        """The candidates are narrowed in the query: not every integration of every merchant."""
        await connect(people.merchant)
        for number in range(5):
            await connect(people.other, store_url=f"unrelated-{number}.myshopify.com")
        sqlite.statements.clear()

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert response.status_code == 200, response.text
        reads = [statement for statement in sqlite.statements if "integrations" in statement.lower()]
        assert len(reads) == 1
        assert " like " in reads[0].lower() and "platform" in reads[0].lower()


class TestTheLogs:
    def everything(self, caplog, capsys) -> str:
        captured = capsys.readouterr()
        return "\n".join([caplog.text, *(r.getMessage() for r in caplog.records), captured.out, captured.err])

    def assert_nothing_of(self, token: str, text: str) -> None:
        assert token not in text
        for part in token.split("."):
            assert part not in text
        for value in (SHOPIFY_USER, SHOPIFY_SESSION, TOKEN_ID, CLIENT_SECRET):
            assert value not in text

    async def test_one_line_for_a_session_granted(self, site, people, connect, caplog, capsys):
        caplog.set_level(logging.DEBUG)
        integration_id = await connect(people.merchant)
        token = id_token()

        response = await site.browser().post(SESSION, headers=bearer(token))

        assert response.status_code == 200, response.text
        lines = [r for r in caplog.records if r.name == ROUTE_LOGGER]
        assert [r.levelno for r in lines] == [logging.INFO]
        message = lines[0].getMessage()
        assert SHOP in message and str(integration_id) in message and str(people.merchant.id) in message
        assert people.merchant.email not in message
        text = self.everything(caplog, capsys)
        self.assert_nothing_of(token, text)
        assert response.json()["access_token"] not in text

    @pytest.mark.parametrize("case", ["not-linked", "ambiguous", "inactive", "invalid", "unconfigured"])
    async def test_nothing_of_the_token_for_a_refusal(
        self, site, people, connect, settings, monkeypatch, caplog, capsys, case
    ):
        caplog.set_level(logging.DEBUG)
        token = id_token()
        if case == "ambiguous":
            await connect(people.merchant)
            await connect(people.other)
        elif case == "inactive":
            await connect(people.inactive)
        elif case == "invalid":
            token = id_token(aud="another-apps-client-id")
        elif case == "unconfigured":
            monkeypatch.setattr(settings, "SHOPIFY_CLIENT_SECRET", None)

        response = await site.browser().post(SESSION, headers=bearer(token))

        assert response.status_code in (401, 403, 409, 503)
        self.assert_nothing_of(token, self.everything(caplog, capsys))
        self.assert_nothing_of(token, response.text)


class TestWhatAnErrorReportWouldCarry:
    """
    BUG-497: Sentry sends the local variables of the frames of an error it reports, and its
    SDK scrubs them by exact name only. A credential is therefore held under a name the SDK
    knows ("token", "secret"), or in no variable at all.
    """

    def test_no_variable_named_like_a_credential_under_a_name_the_sdk_does_not_scrub(self, real_application_modules):
        scrubbed = {name.lower() for name in importlib.import_module("sentry_sdk.scrubber").DEFAULT_DENYLIST}
        route = importlib.import_module("api.v1.routes.auth_shopify")
        verifier = importlib.import_module("services.integration.shopify_session_token")

        assert {"token", "secret"} <= scrubbed
        for function in (route.create_shopify_session, route._bearer_token, verifier.verify_shopify_id_token):
            names = inspect.unwrap(function).__code__.co_varnames
            telling = {name for name in names if "token" in name.lower() or "secret" in name.lower()}
            assert telling <= scrubbed, (function.__name__, sorted(telling - scrubbed))

    def test_the_verified_identity_prints_only_the_shop(self, real_application_modules):
        verifier = importlib.import_module("services.integration.shopify_session_token")
        identity = verifier.verify_shopify_id_token(id_token())

        assert repr(identity) == f"ShopifyIdentity(shop='{SHOP}')"

    async def test_the_link_does_not_print_the_account(self, real_application_modules, db, people, connect):
        """A User prints every field it has, the address and the password hash included."""
        service = importlib.import_module("services.integration.shopify_session_service")
        await connect(people.merchant)

        link = await service.ShopifySessionService(db).link_for_shop(SHOP)

        assert link.user is not None and link.user.email == people.merchant.email
        assert people.merchant.email not in repr(link) and "hashed_password" not in repr(link)


# ---------------------------------------------------------------------------
# The app's own configuration, and the rate limit
# ---------------------------------------------------------------------------


class TestWithoutTheClientIdOrSecret:
    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("SHOPIFY_CLIENT_SECRET", None),
            ("SHOPIFY_CLIENT_SECRET", ""),
            ("SHOPIFY_CLIENT_ID", None),
            ("SHOPIFY_CLIENT_ID", ""),
        ],
    )
    async def test_no_token_can_be_verified(
        self, site, people, connect, settings, monkeypatch, sqlite, caplog, name, value
    ):
        caplog.set_level(logging.DEBUG)
        await connect(people.merchant)
        monkeypatch.setattr(settings, name, value)
        sqlite.statements.clear()

        response = await site.browser().post(SESSION, headers=bearer(id_token()))

        assert (response.status_code, detail(response)) == (503, UNAVAILABLE)
        assert sqlite.statements == []
        lines = [r for r in caplog.records if r.name == ROUTE_LOGGER]
        assert [r.levelno for r in lines] == [logging.ERROR]
        assert lines[0].exc_info is None
        for value_never_logged in (CLIENT_ID, CLIENT_SECRET):
            assert value_never_logged not in caplog.text

    async def test_a_request_without_a_token_is_still_401(self, site, settings, monkeypatch):
        monkeypatch.setattr(settings, "SHOPIFY_CLIENT_SECRET", None)

        response = await site.browser().post(SESSION)

        assert (response.status_code, detail(response)) == (401, INVALID)


class TestTheRateLimit:
    async def test_sixty_a_minute_for_one_address(self, site, people, connect):
        await connect(people.merchant)
        for _attempt in range(3):
            browser = site.browser()
            started = time.monotonic()
            statuses = [(await browser.post(SESSION)).status_code for _ in range(61)]
            if time.monotonic() - started < 50:  # all within one window of the limiter
                break
        else:
            pytest.fail("61 requests took longer than the limiter's window, three times")

        assert statuses == [401] * 60 + [429]
        # Another address is not held back by it, and a good token still gets its session.
        elsewhere = await site.browser().post(SESSION, headers=bearer(id_token()))
        assert elsewhere.status_code == 200, elsewhere.text


# ---------------------------------------------------------------------------
# The lookup itself
# ---------------------------------------------------------------------------


class TestTheLookup:
    @pytest.fixture
    def lookup(self, real_application_modules, db):
        module = importlib.import_module("services.integration.shopify_session_service")
        return SimpleNamespace(module=module, of=module.ShopifySessionService(db).link_for_shop)

    async def test_linked(self, lookup, people, connect):
        integration_id = await connect(people.merchant, status="ERROR")
        waiting = await connect(None, status="DISCONNECTED")

        link = await lookup.of(SHOP)

        assert link.state is lookup.module.ShopLinkState.LINKED
        assert (link.user.id, link.integration_id, link.integration_status.value) == (
            people.merchant.id,
            integration_id,
            "error",
        )
        assert (link.needs_reconnect, link.claim_integration_id) == (True, waiting)

    async def test_not_linked(self, lookup, connect):
        waiting = await connect(None, status="DISCONNECTED")

        link = await lookup.of(SHOP)

        assert link.state is lookup.module.ShopLinkState.NOT_LINKED
        assert (link.user, link.integration_id, link.integration_status) == (None, None, None)
        assert (link.needs_reconnect, link.claim_integration_id) == (False, waiting)

    async def test_ambiguous(self, lookup, people, connect):
        first = await connect(people.merchant)
        second = await connect(people.other)
        await connect(None, status="DISCONNECTED")

        link = await lookup.of(SHOP)

        assert link.state is lookup.module.ShopLinkState.AMBIGUOUS
        assert (link.user, link.integration_id, link.claim_integration_id) == (None, None, None)
        assert set(link.linking_integration_ids) == {first, second}

    @pytest.mark.parametrize(
        "value",
        ["", "cool-store", f"https://{SHOP}", SHOP.upper(), "cool-store.example.com", "%.myshopify.com", None, 17],
    )
    async def test_a_value_that_is_not_a_shop_host_reads_nothing(self, lookup, people, connect, sqlite, value):
        """The route passes the host of a verified token; anything else finds nothing, and asks nothing."""
        await connect(people.merchant)
        sqlite.statements.clear()

        link = await lookup.of(value)

        assert link.state is lookup.module.ShopLinkState.NOT_LINKED
        assert sqlite.statements == []

    async def test_the_rules_are_the_shared_ones(self, lookup):
        """
        Imported, not copied: which integrations are the shop's, which hold a token, which link
        the shop to their owner, and which of two holds the newer pair.
        """
        shopify_auth = importlib.import_module("services.integration.shopify_auth")
        shop_integrations = importlib.import_module("services.integration.shop_integrations")

        assert lookup.module.shopify_integrations_of_shop is shop_integrations.shopify_integrations_of_shop
        assert lookup.module.holds_token is shopify_auth.holds_token
        assert lookup.module.links_its_shop is shopify_auth.links_its_shop
        assert lookup.module.holds_newer_pair is shopify_auth.holds_newer_pair
