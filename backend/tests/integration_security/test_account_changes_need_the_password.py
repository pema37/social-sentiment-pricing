"""
A session alone is not enough to take an account over: PATCH and DELETE /api/v1/users/me.

Until 2026-12-23 any session could change the account's e-mail address without its password
(PATCH /users/me); POST /auth/forgot-password then mailed the reset link to the new address,
and the account was the caller's. DELETE /users/me deactivated it the same way. Inside the
Shopify admin every member of a shop's staff holds such a session: POST /auth/shopify/session
gives whoever opens the app a token of the account the shop is linked to.

What is checked, on the real routes, a real AsyncSession on in-memory SQLite and the real
get_current_user, for the token of that exchange and for the standalone app's session alike:

  * a new e-mail address and the deactivation need the account's current password. Refused, the
    row is as it was (the name sent with the address included), no e-mail goes out, and the new
    address is not looked up: the answer says nothing about who has an account;
  * the name, and the unchanged address in any case, need none;
  * after a change the OLD address gets a notice, with neither address nor any link in it; the
    change holds when the notice cannot be sent;
  * the password reaches no log and no answer, the 422 of a malformed request included;
  * both routes take five requests a minute, as the change of a password does;
  * a password the hasher raises for (a NUL, thousands of characters, no UTF-8 form) is refused with
    a 400 on the change of a password too, as the current one and as the new one;
  * a shop linked to an ADMIN account gets no session at all.
"""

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
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from slowapi.errors import RateLimitExceeded

from core.common_passwords import COMMON_PASSWORD

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL
FRONTEND = "https://app.actualprice.test"  # conftest.FRONTEND_URL

USERS_ME = "/api/v1/users/me"
SESSION = "/api/v1/auth/shopify/session"
LOGIN = "/api/v1/auth/login"
FORGOT = "/api/v1/auth/forgot-password"

CLIENT_ID = "test-client-id"  # conftest.CLIENT_ID
CLIENT_SECRET = "test-client-secret-for-hmac"  # conftest.CLIENT_SECRET
SHOP = "cool-store.myshopify.com"

PASSWORD = "the-merchants-own-passphrase"
WRONG = "a-guess-of-the-staff"
OLD = "merchant@example.com"
NEW = "staff.member@example.net"
SUPPORT = "support@getactualprice.com"

ASK_FOR_EMAIL = "Enter your current password to change your e-mail address."
ASK_FOR_DEACTIVATION = "Enter your current password to deactivate your account."
INCORRECT = "Current password is incorrect"

NOTICE_CATEGORY = "email_change_notice"
CONFIRMATION_CATEGORY = "email_confirmation"  # to the new address: test_email_confirmation.py
RESET_CATEGORY = "password_reset"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def id_token() -> str:
    """The Shopify ID token of a member of the shop's staff, good for a minute."""
    now = int(time.time())
    claims = {
        "iss": f"https://{SHOP}/admin",
        "dest": f"https://{SHOP}",
        "aud": CLIENT_ID,
        "sub": "99999999",
        "exp": now + 60,
        "nbf": now - 1,
        "iat": now - 1,
        "jti": "f8912129-1af6-4cad-9ca3-76b0f7621087",
        "sid": "a-shopify-session",
    }
    signing_input = f"{b64(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode())}.{b64(json.dumps(claims).encode())}"
    signature = hmac.new(CLIENT_SECRET.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{b64(signature)}"


@pytest.fixture(scope="module")
def auth_routes(real_application_modules):
    return importlib.import_module("api.v1.routes.auth")


@pytest.fixture(scope="module")
def users_routes(auth_routes):
    return importlib.import_module("api.v1.routes.users")


@pytest.fixture(scope="module")
def password_hash(real_application_modules) -> str:
    return importlib.import_module("core.security").hash_password(PASSWORD)


class Outbox:
    """Stands in for SendGrid's API: records each message; `answer` may raise or refuse."""

    def __init__(self):
        self.messages: list[dict] = []
        self.answer = lambda: httpx.Response(202, headers={"X-Message-Id": "msg-1"})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.messages.append(json.loads(request.content))
        return self.answer()

    @property
    def sent(self) -> list[tuple[str, str]]:
        """(category, recipient) of each message."""
        return [(m["categories"][0], m["personalizations"][0]["to"][0]["email"]) for m in self.messages]


@pytest.fixture
def outbox(settings, monkeypatch):
    box = Outbox()
    monkeypatch.setattr(settings, "SENDGRID_API_KEY", "SG.test-key-never-real")
    monkeypatch.setattr(settings, "SENDGRID_FROM_EMAIL", "no-reply@actualprice.test")
    client = importlib.import_module("services.notification.sendgrid_client")
    monkeypatch.setattr(client, "_TRANSPORT", httpx.MockTransport(box))
    return box


@pytest.fixture
def session_store(real_application_modules, monkeypatch):
    """
    Redis, in memory: POST /users/me/change-password records there that it ended the account's
    sessions (test_password_change_ends_sessions.py). Without it the route answers 503.
    """

    class InMemory:
        async def set(self, name, value, ex=None):
            return True

    monkeypatch.setattr(importlib.import_module("core.token_revocation"), "_get_client", InMemory)


@pytest_asyncio.fixture
async def site(auth_routes, users_routes, session_factory, session_store, settings, outbox, monkeypatch):
    """The auth and users routes; `site.browser()` is a client with an address (a rate limit) of its own."""
    monkeypatch.setattr(settings, "CORS_ORIGINS", FRONTEND)
    rate_limit = importlib.import_module("core.rate_limit")
    handlers = importlib.import_module("core.exception_handlers")
    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.add_exception_handler(HTTPException, handlers.http_exception_handler)
    app.include_router(auth_routes.router, prefix="/api/v1")
    app.include_router(users_routes.router, prefix="/api/v1")

    async def _get_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[auth_routes.get_session] = _get_session
    clients = []
    addresses = iter(range(1, 255))

    def browser(**headers) -> httpx.AsyncClient:
        client = _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url=BACKEND,
            headers={"X-Real-IP": f"203.0.113.{next(addresses)}", **headers},
        )
        clients.append(client)
        return client

    rate_limit.limiter.reset()
    yield SimpleNamespace(app=app, browser=browser)
    for client in clients:
        await client.aclose()
    rate_limit.limiter.reset()


@pytest_asyncio.fixture
async def account(db, tables, password_hash):
    """account(email, ...) stores an account whose password is PASSWORD."""

    async def store(email=OLD, **values):
        user = tables.User(email=email, hashed_password=password_hash, full_name="Mia Merchant", **values)
        db.add(user)
        await db.commit()
        return user.id

    return store


@pytest.fixture
def link_shop(db, tables):
    async def link(user_id):
        token = importlib.import_module("core.encryption").encrypt_token("shpat_the_merchants_offline_token")
        row = tables.Integration(
            user_id=user_id,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url=SHOP,
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=token,
        )
        db.add(row)
        await db.commit()

    return link


@pytest.fixture
def stored(session_factory, tables):
    """stored(user_id): the account's row as another session reads it."""

    async def read(user_id):
        async with session_factory() as session:
            user = await session.get(tables.User, user_id)
            return (user.email, user.username, user.full_name, user.is_active, user.updated_at)

    return read


@pytest_asyncio.fixture(params=["shopify staff", "standalone"])
async def signed_in(request, site, account, link_shop):
    """
    The merchant's account and a client signed in to it: a member of the shop's staff through the
    real exchange of an ID token, or a browser that holds the standalone app's cookies.
    """
    user_id = await account()
    if request.param == "shopify staff":
        await link_shop(user_id)
        exchange = await site.browser().post(SESSION, headers={"Authorization": f"Bearer {id_token()}"})
        assert exchange.status_code == 200, exchange.text
        client = site.browser(Authorization=f"Bearer {exchange.json()['access_token']}")
    else:
        client = site.browser(Origin=FRONTEND)
        login = await client.post(LOGIN, json={"email": OLD, "password": PASSWORD})
        assert login.status_code == 200, login.text
        assert "ssp_access_token" in client.cookies
    return SimpleNamespace(client=client, user_id=user_id)


async def delete(client, body=None, **kwargs):
    if body is not None:
        kwargs["json"] = body
    return await client.request("DELETE", USERS_ME, **kwargs)


# ---------------------------------------------------------------------------
# Refused: without the password, or with a wrong one
# ---------------------------------------------------------------------------

NO_PASSWORD = [
    pytest.param({}, "ask", id="none"),
    pytest.param({"current_password": None}, "ask", id="null"),
    pytest.param({"current_password": ""}, "ask", id="empty"),
    pytest.param({"current_password": WRONG}, INCORRECT, id="wrong"),
    pytest.param({"current_password": PASSWORD.upper()}, INCORRECT, id="other-case"),
    # The password hasher raises for these; no password it has hashed holds them.
    pytest.param({"current_password": f"{PASSWORD}\x00"}, INCORRECT, id="nul"),
    pytest.param({"current_password": "x" * 5000}, INCORRECT, id="too-long"),
]


class TestWithoutThePassword:
    @pytest.mark.parametrize(("password", "answer"), NO_PASSWORD)
    async def test_the_email_stays_and_so_does_everything_sent_with_it(
        self, signed_in, stored, outbox, password, answer
    ):
        before = await stored(signed_in.user_id)

        response = await signed_in.client.patch(
            USERS_ME, json={"email": NEW, "full_name": "Someone Else", "username": "someone", **password}
        )

        expected = ASK_FOR_EMAIL if answer == "ask" else answer
        assert (response.status_code, response.json()["detail"]) == (400, expected)
        assert await stored(signed_in.user_id) == before
        assert outbox.sent == []

    @pytest.mark.parametrize(("password", "answer"), NO_PASSWORD)
    async def test_the_account_stays_active(self, signed_in, stored, outbox, password, answer):
        before = await stored(signed_in.user_id)

        response = await delete(signed_in.client, password)

        expected = ASK_FOR_DEACTIVATION if answer == "ask" else answer
        assert (response.status_code, response.json()["detail"]) == (400, expected)
        assert await stored(signed_in.user_id) == before
        assert outbox.sent == []

    @pytest.mark.parametrize(
        "names",
        [
            pytest.param({"full_name": "Mia \ud800"}, id="name-no-utf-8-form"),
            pytest.param({"full_name": "Mia \x00"}, id="name-nul"),
            pytest.param({"full_name": "x" * 256}, id="name-longer-than-its-column"),
            pytest.param({"username": "mia\ud800"}, id="username-no-utf-8-form"),
            pytest.param({"username": "mia\x00"}, id="username-nul"),
        ],
    )
    async def test_a_name_the_database_cannot_hold(self, signed_in, stored, names):
        """A 422 as at POST /auth/register, not a 500 from the database's driver."""
        before = await stored(signed_in.user_id)

        response = await signed_in.client.patch(
            USERS_ME, content=json.dumps(names), headers={"Content-Type": "application/json"}
        )

        assert response.status_code == 422, response.text
        assert [error["loc"] for error in response.json()["detail"]] == [["body", *names]]
        assert await stored(signed_in.user_id) == before

    @pytest.mark.parametrize("method", ["PATCH", "DELETE"])
    async def test_a_password_with_no_utf8_form(self, signed_in, stored, method):
        """JSON can name half of a surrogate pair; the password hasher raises for it."""
        before = await stored(signed_in.user_id)
        body = json.dumps({"email": NEW, "current_password": f"{PASSWORD}\ud800"})

        response = await signed_in.client.request(
            method, USERS_ME, content=body, headers={"Content-Type": "application/json"}
        )

        assert (response.status_code, response.json()["detail"]) == (400, INCORRECT)
        assert await stored(signed_in.user_id) == before

    async def test_a_deactivation_without_a_body(self, signed_in, stored):
        response = await delete(signed_in.client)

        assert (response.status_code, response.json()["detail"]) == (400, ASK_FOR_DEACTIVATION)
        assert (await stored(signed_in.user_id))[3] is True

    async def test_the_takeover_ends_at_its_first_step(self, site, signed_in, outbox):
        """The path of the review: change the address, ask for a reset link, receive it."""
        await signed_in.client.patch(USERS_ME, json={"email": NEW})

        await site.browser().post(FORGOT, json={"email": NEW})
        assert outbox.sent == []

        await site.browser().post(FORGOT, json={"email": OLD})
        assert outbox.sent == [(RESET_CATEGORY, OLD)]

    @pytest.mark.parametrize("password", [{}, {"current_password": WRONG}], ids=["none", "wrong"])
    async def test_the_answer_does_not_tell_whether_the_address_has_an_account(
        self, signed_in, account, sqlite, password
    ):
        await account("other@example.com")
        sqlite.statements.clear()

        taken = await signed_in.client.patch(USERS_ME, json={"email": "other@example.com", **password})
        statements_taken = list(sqlite.statements)
        sqlite.statements.clear()
        free = await signed_in.client.patch(USERS_ME, json={"email": NEW, **password})

        assert taken.status_code == free.status_code == 400
        assert taken.json()["detail"] == free.json()["detail"]
        # The new address is not looked up: the only statement reads the signed-in account.
        assert statements_taken == sqlite.statements
        assert len(statements_taken) == 1

    async def test_an_account_whose_hash_cannot_be_read(self, site, signed_in, db, tables, stored, caplog):
        """Not a 500, and not a way in: the log says that the hash is the problem."""
        user = await db.get(tables.User, signed_in.user_id)
        user.hashed_password = "not-a-hash"
        await db.commit()
        caplog.set_level(logging.DEBUG)

        response = await signed_in.client.patch(USERS_ME, json={"email": NEW, "current_password": PASSWORD})

        assert (response.status_code, response.json()["detail"]) == (400, INCORRECT)
        assert (await stored(signed_in.user_id))[0] == OLD
        assert "UnknownHashError" in caplog.text


# ---------------------------------------------------------------------------
# What needs no password
# ---------------------------------------------------------------------------


class TestWhatNeedsNoPassword:
    async def test_the_names(self, signed_in, stored, outbox):
        response = await signed_in.client.patch(USERS_ME, json={"full_name": "Mia M.", "username": "mia"})

        assert response.status_code == 200, response.text
        assert (response.json()["full_name"], response.json()["username"]) == ("Mia M.", "mia")
        assert (await stored(signed_in.user_id))[:3] == (OLD, "mia", "Mia M.")
        assert outbox.sent == []

    @pytest.mark.parametrize("email", [OLD, "Merchant@Example.COM"])
    async def test_the_unchanged_address(self, signed_in, stored, outbox, email):
        response = await signed_in.client.patch(USERS_ME, json={"email": email, "full_name": "Mia M."})

        assert response.status_code == 200, response.text
        assert (await stored(signed_in.user_id))[:3] == (OLD, None, "Mia M.")
        assert outbox.sent == []

    async def test_an_address_stored_with_capitals_is_left_alone(self, site, account, stored, outbox, settings):
        user_id = await account("Merchant@Example.com")
        token = importlib.import_module("core.security").create_access_token({"sub": str(user_id), "role": "USER"})

        response = await site.browser(Authorization=f"Bearer {token}").patch(USERS_ME, json={"email": OLD})

        assert (response.status_code, response.json()["email"]) == (200, "Merchant@Example.com")
        assert (await stored(user_id))[0] == "Merchant@Example.com"
        assert outbox.sent == []


# ---------------------------------------------------------------------------
# With the password
# ---------------------------------------------------------------------------


class TestWithThePassword:
    async def test_the_address_changes_and_the_old_one_is_told(self, site, signed_in, stored, outbox):
        response = await signed_in.client.patch(
            USERS_ME, json={"email": "New.Address@Example.net", "full_name": "Mia M.", "current_password": PASSWORD}
        )

        assert response.status_code == 200, response.text
        assert set(response.json()) == {
            "id",
            "email",
            "username",
            "full_name",
            "role",
            "is_active",
            "email_verified",
            "eth_wallet_address",
            "bsv_wallet_address",
        }
        assert response.json()["email"] == "new.address@example.net"
        assert (await stored(signed_in.user_id))[:3] == ("new.address@example.net", None, "Mia M.")
        assert outbox.sent == [(NOTICE_CATEGORY, OLD), (CONFIRMATION_CATEGORY, "new.address@example.net")]

        login = await site.browser().post(LOGIN, json={"email": "new.address@example.net", "password": PASSWORD})
        assert login.status_code == 200

    async def test_an_address_in_use(self, signed_in, account, stored, outbox):
        await account("other@example.com")
        before = await stored(signed_in.user_id)

        response = await signed_in.client.patch(
            USERS_ME, json={"email": "Other@example.com", "full_name": "X", "current_password": PASSWORD}
        )

        assert (response.status_code, response.json()["detail"]) == (400, "Email already in use")
        assert await stored(signed_in.user_id) == before
        assert outbox.sent == []

    async def test_a_username_in_use_keeps_the_address(self, signed_in, account, stored, outbox):
        await account("other@example.com", username="taken")
        before = await stored(signed_in.user_id)

        response = await signed_in.client.patch(
            USERS_ME, json={"email": NEW, "username": "taken", "current_password": PASSWORD}
        )

        assert (response.status_code, response.json()["detail"]) == (400, "Username already in use")
        assert await stored(signed_in.user_id) == before
        assert outbox.sent == []

    async def test_the_account_is_deactivated(self, signed_in, stored, outbox):
        response = await delete(signed_in.client, {"current_password": PASSWORD})

        assert (response.status_code, response.json()) == (200, {"message": "Account deactivated successfully"})
        assert (await stored(signed_in.user_id))[:4] == (OLD, None, "Mia Merchant", False)
        assert (await signed_in.client.get(USERS_ME)).status_code == 403
        assert outbox.sent == []

    async def test_the_change_holds_without_a_configured_provider(
        self, signed_in, stored, outbox, settings, monkeypatch
    ):
        monkeypatch.setattr(settings, "SENDGRID_API_KEY", "")

        response = await signed_in.client.patch(USERS_ME, json={"email": NEW, "current_password": PASSWORD})

        assert response.status_code == 200, response.text
        assert (await stored(signed_in.user_id))[0] == NEW
        assert outbox.sent == []

    async def test_the_change_holds_when_the_notice_fails(self, signed_in, stored, outbox):
        def unreachable():
            raise httpx.ConnectError("refused")

        outbox.answer = unreachable

        response = await signed_in.client.patch(USERS_ME, json={"email": NEW, "current_password": PASSWORD})

        assert response.status_code == 200, response.text
        assert (await stored(signed_in.user_id))[0] == NEW

    async def test_the_notice_does_not_wait_with_an_open_transaction(self, signed_in, outbox, sqlite, monkeypatch):
        """The connection is back in the pool while the provider takes its time."""
        from sqlalchemy import event

        open_transactions = []
        event.listen(sqlite.engine.sync_engine, "begin", lambda conn: open_transactions.append(1))
        for ending in ("commit", "rollback"):
            event.listen(sqlite.engine.sync_engine, ending, lambda conn: open_transactions.pop())
        seen = []

        def answer():
            seen.append(len(open_transactions))
            return httpx.Response(202)

        outbox.answer = answer

        await signed_in.client.patch(USERS_ME, json={"email": NEW, "current_password": PASSWORD})

        assert seen == [0, 0]  # the notice, and the confirmation to the new address


# ---------------------------------------------------------------------------
# The notice
# ---------------------------------------------------------------------------


class TestTheNotice:
    @pytest.fixture
    def notice(self, real_application_modules, outbox):
        # The notices to one address are counted, also over the tests.
        importlib.import_module("core.rate_limit").limiter.reset()
        return importlib.import_module("services.notification.email_change_notice")

    async def test_what_it_says(self, notice, outbox):
        await notice.send_email_change_notice(uuid4(), OLD)

        (message,) = outbox.messages
        assert message["personalizations"] == [{"to": [{"email": OLD}]}]
        assert message["subject"] == "The e-mail address of your ActualPrice account was changed"
        assert [part["type"] for part in message["content"]] == ["text/plain", "text/html"]
        for part in message["content"]:
            text = part["value"]
            assert "was changed" in text
            assert "If you did not change it, contact support right away" in text
            assert SUPPORT in text
            assert OLD not in text
            # No link but the support address: nothing to imitate, and no credential.
            assert "http" not in text and "token" not in text
        assert message["tracking_settings"]["click_tracking"]["enable"] is False

    async def test_the_new_address_is_in_no_part_of_it(self, signed_in, outbox):
        await signed_in.client.patch(USERS_ME, json={"email": NEW, "current_password": PASSWORD})

        assert [category for category, _ in outbox.sent] == [NOTICE_CATEGORY, CONFIRMATION_CATEGORY]
        assert NEW not in json.dumps(outbox.messages[0])

    async def test_nothing_without_a_configured_provider(self, notice, outbox, settings, monkeypatch, caplog):
        monkeypatch.setattr(settings, "SENDGRID_FROM_EMAIL", None)
        caplog.set_level(logging.DEBUG)

        await notice.send_email_change_notice(uuid4(), OLD)

        assert outbox.messages == []
        assert "SendGrid is not configured" in caplog.text
        assert OLD not in caplog.text

    @pytest.mark.parametrize("failure", ["refused", "unreachable", "unexpected"])
    async def test_a_failure_raises_nothing_and_names_nobody(self, notice, outbox, monkeypatch, caplog, failure):
        async def explode(**_message):
            raise RuntimeError(f"cannot write to {OLD}")

        def unreachable():
            raise httpx.ConnectError(f"no route for {OLD}")

        if failure == "refused":
            outbox.answer = lambda: httpx.Response(403, json={"errors": [{"message": OLD}]})
        elif failure == "unreachable":
            outbox.answer = unreachable
        else:
            monkeypatch.setattr(notice.sendgrid_client, "send_mail", explode)
        caplog.set_level(logging.INFO)

        await notice.send_email_change_notice(uuid4(), OLD)

        assert "E-mail change notice not sent" in caplog.text
        assert OLD not in caplog.text


# ---------------------------------------------------------------------------
# The password stays where it was typed
# ---------------------------------------------------------------------------


class TestThePasswordIsNotRepeated:
    @pytest.mark.parametrize(
        ("method", "path", "content"),
        [
            pytest.param("PATCH", USERS_ME, {"email": NEW, "current_password": ["s3cret-typed"]}, id="patch-list"),
            pytest.param("PATCH", USERS_ME, {"email": NEW, "current_password": {"a": "s3cret-typed"}}, id="patch-dict"),
            pytest.param("PATCH", USERS_ME, ["s3cret-typed"], id="patch-not-an-object"),
            pytest.param("PATCH", USERS_ME, {"email": "x", "current_password": "s3cret-typed"}, id="patch-email"),
            pytest.param("DELETE", USERS_ME, {"current_password": ["s3cret-typed"]}, id="delete-list"),
            pytest.param("DELETE", USERS_ME, "s3cret-typed", id="delete-not-an-object"),
            # The same answer of the route beside them, which holds a password too.
            pytest.param(
                "POST", f"{USERS_ME}/change-password", {"current_password": "s3cret-typed"}, id="change-password"
            ),
        ],
    )
    async def test_the_answer_to_a_malformed_request(self, signed_in, stored, method, path, content):
        """FastAPI's answer repeats the input it refused: here it names the field and the reason only."""
        before = await stored(signed_in.user_id)

        response = await signed_in.client.request(
            method, path, content=json.dumps(content), headers={"Content-Type": "application/json"}
        )

        assert response.status_code == 422, response.text
        assert "s3cret" not in response.text
        errors = response.json()["detail"]
        assert errors and all({"type", "loc", "msg"} <= set(error) and "input" not in error for error in errors)
        assert await stored(signed_in.user_id) == before

    async def test_nothing_in_the_logs(self, signed_in, caplog, capsys):
        caplog.set_level(logging.DEBUG)
        # The driver of the test database prints every statement with its values at DEBUG.
        caplog.set_level(logging.INFO, logger="aiosqlite")

        await signed_in.client.patch(USERS_ME, json={"email": NEW, "current_password": WRONG})
        await signed_in.client.patch(USERS_ME, json={"email": NEW, "current_password": PASSWORD})
        await delete(signed_in.client, {"current_password": WRONG})

        captured = capsys.readouterr()
        logged = caplog.text + captured.out + captured.err
        for secret in (WRONG, PASSWORD, NEW, OLD):
            assert secret not in logged
        assert f"E-mail address of user {signed_in.user_id} changed" in logged

    def test_the_requests_do_not_print_it(self, users_routes):
        for request in (
            users_routes.UserUpdateRequest(email=NEW, current_password=PASSWORD),
            users_routes.AccountDeactivationRequest(current_password=PASSWORD),
            users_routes.PasswordChangeRequest(current_password=PASSWORD, new_password=PASSWORD),
        ):
            assert PASSWORD not in repr(request)


# ---------------------------------------------------------------------------
# A new password
# ---------------------------------------------------------------------------

CHANGE_PASSWORD = f"{USERS_ME}/change-password"
ANOTHER = "another-passphrase-of-the-merchant"
UNUSABLE = "New password has characters that cannot be used"


class TestANewPassword:
    async def change(self, client, current, new):
        """json= has no form for half of a surrogate pair; the escape in this text has."""
        body = json.dumps({"current_password": current, "new_password": new})
        return await client.post(CHANGE_PASSWORD, content=body, headers={"Content-Type": "application/json"})

    def no_error_and_no_password_logged(self, caplog) -> bool:
        errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
        return not errors and PASSWORD not in caplog.text and ANOTHER not in caplog.text

    async def signs_in_with(self, site, password) -> bool:
        answer = await site.browser(Origin=FRONTEND).post(LOGIN, json={"email": OLD, "password": password})
        assert answer.status_code in (200, 401), answer.text
        return answer.status_code == 200

    @pytest.mark.parametrize(
        "current",
        [
            pytest.param("", id="empty"),
            pytest.param(WRONG, id="wrong"),
            # The password hasher raises for these: each was a 500.
            pytest.param(f"{PASSWORD}\x00", id="nul"),
            pytest.param("x" * 5000, id="too-long"),
            pytest.param(f"{PASSWORD}\ud800", id="no-utf8-form"),
        ],
    )
    async def test_needs_the_current_one(self, site, signed_in, current, caplog):
        response = await self.change(signed_in.client, current, ANOTHER)

        assert (response.status_code, response.json()["detail"]) == (400, INCORRECT)
        assert self.no_error_and_no_password_logged(caplog)
        assert await self.signs_in_with(site, PASSWORD)

    @pytest.mark.parametrize(
        ("new", "answer"),
        [
            pytest.param(PASSWORD, "New password must be different from current password", id="same"),
            pytest.param("seven-7", "New password must be at least 8 characters", id="short"),
            pytest.param("Password123!", COMMON_PASSWORD, id="common"),  # BUG-731
            # As POST /auth/reset-password; the last two were a 500.
            pytest.param("x" * 129, "New password must be at most 128 characters", id="long"),
            pytest.param(f"{ANOTHER}\x00", UNUSABLE, id="nul"),
            pytest.param(f"{ANOTHER}\ud800", UNUSABLE, id="no-utf8-form"),
        ],
    )
    async def test_that_is_refused_leaves_the_old_one(self, site, signed_in, new, answer, caplog):
        response = await self.change(signed_in.client, PASSWORD, new)

        assert (response.status_code, response.json()["detail"]) == (400, answer)
        assert self.no_error_and_no_password_logged(caplog) and new not in caplog.text
        assert await self.signs_in_with(site, PASSWORD)

    @pytest.mark.parametrize(
        "new", ["8-chars!", "long " * 25 + "end", "pässwörd-mit-ümlauten"], ids=["8", "128", "umlauts"]
    )
    async def test_replaces_the_old_one(self, site, signed_in, new):
        response = await self.change(signed_in.client, PASSWORD, new)

        assert response.status_code == 200, response.text
        assert await self.signs_in_with(site, new)
        assert not await self.signs_in_with(site, PASSWORD)


# ---------------------------------------------------------------------------
# The rate limit
# ---------------------------------------------------------------------------


class TestTheRateLimit:
    @pytest.mark.parametrize("method", ["PATCH", "DELETE"])
    async def test_five_a_minute(self, signed_in, method):
        """A session is no licence to guess the password."""
        guess = {"email": NEW, "current_password": WRONG}

        answers = [await signed_in.client.request(method, USERS_ME, json=guess) for _ in range(6)]

        assert [answer.status_code for answer in answers] == [400] * 5 + [429]


# ---------------------------------------------------------------------------
# An administrator's shop
# ---------------------------------------------------------------------------


class TestAnAdministratorsShop:
    async def test_the_staff_gets_no_session(self, site, account, link_shop):
        """It carried the ADMIN role: GET /users/ listed every user of ActualPrice to the shop's staff."""
        await link_shop(await account(role="ADMIN"))

        response = await site.browser().post(SESSION, headers={"Authorization": f"Bearer {id_token()}"})

        assert response.status_code == 403
        assert response.json()["detail"]["error_code"] == "ADMIN_ACCOUNT"
        assert "access_token" not in response.text
