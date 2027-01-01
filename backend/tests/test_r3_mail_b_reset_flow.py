"""
A forgotten password can be reset, once, by the account's owner (BUG-352).

The whole run, against the real auth routes on a real database session (in-memory SQLite) and
an httpx.MockTransport in place of SendGrid (no e-mail is sent): POST /forgot-password e-mails a
link, the token in that link resets the password through POST /reset-password, and the same
token is refused afterwards. POST /forgot-password closes its database session before the
e-mail goes out.

And POST /reset-password on its own:
  * a token is used up by the reset it allows, and by any later change of the account
    (users.updated_at later than the token's iat);
  * an inactive account cannot reset its password (until now it could);
  * every refusal is a 400, never a 401: a 401 would send the browser through the API client's
    session refresh and on to the login page as an expired session;
  * the new password is 8 to 128 characters (a longer one made the password hasher answer 500
    past 4096 characters, and bcrypt reads only the first 72 bytes anyway);
  * a reset confirms the address the link went to (BUG-914), and only that one.

The application modules are imported from the real settings, like tests/test_api_health.py
does: run with test values in the environment and without backend/.env, as CI does.
"""

import contextlib
import importlib
import importlib.util
import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from jose import jwt
from slowapi.errors import RateLimitExceeded
from sqlalchemy import DateTime, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

# The first test pays for importing the models, the database layer and the password hasher.
pytestmark = pytest.mark.timeout(180)

AUTH_ROUTES = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "auth.py"
FORGOT = "/api/v1/auth/forgot-password"
RESET = "/api/v1/auth/reset-password"

EMAIL = "forgetful.owner@example.com"
OLD_PASSWORD = "old-password-1"
NEW_PASSWORD = "the-merchants-new-one"
LONG = "four seldom kettles whistle, " * 200  # its first 8, 9, 10 ... characters are passwords that nobody else has
REFUSED = {"detail": "Invalid or expired reset token"}

API_KEY = "SG.test-key-never-real"
FROM_ADDRESS = "no-reply@actualprice.test"
FRONTEND_URL = "https://app.actualprice.test"

AN_HOUR_AGO = datetime.now(UTC) - timedelta(hours=1)


# ---------------------------------------------------------------------------
# The real routes, not other test files' stand-ins
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: the routes are loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: the routes are loaded on the real core.logging."""


# Everything first-party except the models.* table modules: a SQLModel table can be defined
# only once per process, so the table modules that are already imported are reused.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {
        name: module
        for name, module in sys.modules.items()
        if name.split(".", 1)[0] in _APPLICATION_PACKAGES or name == "models"
    }


@pytest.fixture(scope="module")
def app_modules():
    """The auth routes loaded from their file, on freshly imported application modules."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            importlib.import_module("core.rate_limit")
        spec = importlib.util.spec_from_file_location("reset_flow_auth_routes", AUTH_ROUTES)
        auth = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(auth)
        importlib.import_module("models")  # every table class, so that User's relationships resolve
        yield SimpleNamespace(
            auth=auth,
            security=importlib.import_module("core.security"),
            settings=importlib.import_module("core.config").settings,
            sendgrid_client=importlib.import_module("services.notification.sendgrid_client"),
            token_revocation=importlib.import_module("core.token_revocation"),
            User=importlib.import_module("models.user").User,
        )
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


# ---------------------------------------------------------------------------
# The database: in-memory SQLite, with the column types Postgres has
# ---------------------------------------------------------------------------


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    """Text column: a column declared UUID has NUMERIC affinity in SQLite and mangles all-digit ids."""
    return "CHAR(32)"


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    """SQLite has no JSONB; its JSON type stores the same documents."""
    return "JSON"


class _TimestampTZ(SQLITE_DATETIME):
    """
    DateTime(timezone=True) the way Postgres returns it: aware, in UTC. SQLite returns naive
    values, which .timestamp() would read as local time: the route compares users.updated_at
    with the token's iat.
    """

    def bind_processor(self, dialect):
        process = super().bind_processor(dialect)

        def to_utc(value):
            if isinstance(value, datetime) and value.tzinfo is not None:
                value = value.astimezone(UTC)
            return process(value)

        return to_utc if self.timezone else process

    def result_processor(self, dialect, coltype):
        process = super().result_processor(dialect, coltype)

        def as_utc(value):
            value = process(value)
            return value if value is None else value.replace(tzinfo=UTC)

        return as_utc if self.timezone else process


@pytest_asyncio.fixture
async def database(app_modules):
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[app_modules.User.__table__])
    sessions = async_sessionmaker(engine, expire_on_commit=False)  # as db/session.py configures them
    yield sessions
    await engine.dispose()


class Accounts:
    """Users in the test database."""

    def __init__(self, sessions, modules):
        self.sessions = sessions
        self.modules = modules

    async def add(self, *, email=EMAIL, password=OLD_PASSWORD, is_active=True, updated_at=AN_HOUR_AGO) -> uuid.UUID:
        user = self.modules.User(
            email=email,
            hashed_password=self.modules.security.hash_password(password),
            is_active=is_active,
            created_at=AN_HOUR_AGO,
            updated_at=updated_at,
        )
        async with self.sessions() as session:
            session.add(user)
            await session.commit()
            return user.id

    async def get(self, user_id: uuid.UUID):
        async with self.sessions() as session:
            return await session.get(self.modules.User, user_id)

    async def password_is(self, user_id: uuid.UUID, password: str) -> bool:
        return self.modules.security.verify_password(password, (await self.get(user_id)).hashed_password)

    async def change_name(self, user_id: uuid.UUID, full_name: str) -> None:
        """A later change of the account, any change: users.updated_at moves on (its onupdate)."""
        async with self.sessions() as session:
            await session.execute(
                update(self.modules.User).where(self.modules.User.id == user_id).values(full_name=full_name)
            )
            await session.commit()


@pytest.fixture
def accounts(database, app_modules):
    return Accounts(database, app_modules)


# ---------------------------------------------------------------------------
# SendGrid and the application
# ---------------------------------------------------------------------------


class Provider:
    """Stands in for SendGrid's API: records each request and answers 202."""

    def __init__(self):
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(202, headers={"X-Message-Id": "msg-1"})

    def payloads(self) -> list[dict]:
        return [json.loads(request.content) for request in self.requests]


@pytest.fixture
def provider(app_modules, monkeypatch):
    settings = app_modules.settings
    monkeypatch.setattr(settings, "SENDGRID_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "SENDGRID_FROM_EMAIL", FROM_ADDRESS)
    monkeypatch.setattr(settings, "FRONTEND_URL", FRONTEND_URL)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    provider = Provider()
    monkeypatch.setattr(app_modules.sendgrid_client, "_TRANSPORT", httpx.MockTransport(provider))
    return provider


def _application(auth, session_dependency) -> FastAPI:
    """The auth routes behind the real rate limiter, with `session_dependency` in place of get_session."""
    app = FastAPI(title="Test - password reset")
    app.state.limiter = auth.limiter
    app.add_exception_handler(RateLimitExceeded, importlib.import_module("core.rate_limit").rate_limit_exceeded_handler)
    app.include_router(auth.router, prefix="/api/v1")
    app.dependency_overrides[auth.get_session] = session_dependency
    return app


class SessionStore:
    """Redis, in memory, as POST /reset-password uses it: it records when it ended the account's sessions."""

    def __init__(self):
        self.written: list[str] = []

    async def set(self, name, value, ex=None):
        self.written.append(name)
        return True


@pytest.fixture
def session_store(app_modules, monkeypatch):
    """What it does to the sessions is tested in integration_security/test_password_change_ends_sessions.py."""
    store = SessionStore()
    monkeypatch.setattr(app_modules.token_revocation, "_get_client", lambda: store)
    return store


@pytest_asyncio.fixture
async def api(app_modules, database, provider, session_store):
    auth = app_modules.auth

    async def session():
        async with database() as db_session:
            yield db_session

    app = _application(auth, session)
    auth.limiter.reset()  # every test starts with the full budget of every limit
    callers = iter(range(1, 250))

    async def post(path: str, body: dict) -> httpx.Response:
        # One caller per request: these tests are about the routes, not about the IP limits.
        headers = {"X-Real-IP": f"198.51.100.{next(callers)}"}
        return await client.post(path, json=body, headers=headers)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://api.actualprice.test"
    ) as client:
        yield SimpleNamespace(post=post)
    auth.limiter.reset()


def _reset_token(app_modules, user_id) -> str:
    return app_modules.security.create_reset_token(str(user_id))


def _link_and_token(payload: dict) -> tuple[str, str]:
    text = next(part["value"] for part in payload["content"] if part["type"] == "text/plain")
    link = next(word for word in text.split() if word.startswith(f"{FRONTEND_URL}/reset-password?"))
    [token] = parse_qs(urlsplit(link).query)["token"]
    return link, token


# ---------------------------------------------------------------------------
# The whole run
# ---------------------------------------------------------------------------


async def test_request_email_reset_and_the_old_token_is_refused(api, accounts, provider):
    user_id = await accounts.add()

    # 1. The owner asks for a reset link.
    asked = await api.post(FORGOT, {"email": EMAIL})
    assert (asked.status_code, asked.json()) == (200, {"message": "If that email exists, a reset link has been sent"})

    # 2. One e-mail, to the account's address, with a link to the frontend's reset page.
    [message] = provider.payloads()
    assert message["personalizations"] == [{"to": [{"email": EMAIL}]}]
    link, token = _link_and_token(message)
    assert link.startswith(f"{FRONTEND_URL}/reset-password?token=")
    html = next(part["value"] for part in message["content"] if part["type"] == "text/html")
    assert f'href="{link}"' in html

    # 3. The token in the link sets a new password.
    reset = await api.post(RESET, {"token": token, "new_password": NEW_PASSWORD})
    assert (reset.status_code, reset.json()) == (200, {"message": "Password reset successfully"})
    assert await accounts.password_is(user_id, NEW_PASSWORD)
    assert not await accounts.password_is(user_id, OLD_PASSWORD)

    # 4. The same link cannot be used again, by the owner or by anyone who saw it.
    again = await api.post(RESET, {"token": token, "new_password": "attacker-password-3"})
    assert (again.status_code, again.json()) == (400, REFUSED)
    assert await accounts.password_is(user_id, NEW_PASSWORD)


async def test_the_database_session_is_closed_before_the_email_goes_out(
    app_modules, database, accounts, provider, monkeypatch
):
    """
    FastAPI ends a dependency with yield after the answer has been sent, background tasks
    included, unless the dependency's scope is "function". Until now POST /forgot-password kept
    its session open while the e-mail went out, the connection idle in the transaction of the
    lookup for as long as SendGrid took (up to ten seconds a phase): a few slow sends could take
    every connection of the pool from the rest of the application.
    """
    await accounts.add()
    events: list[str] = []
    opened = []

    async def session():
        async with database() as db_session:  # as db/session.py's get_session does
            opened.append(db_session)
            yield db_session
        events.append("session closed")

    def sendgrid(request: httpx.Request) -> httpx.Response:
        held = opened[0].in_transaction()
        events.append("e-mail sent while the session held a transaction" if held else "e-mail sent")
        return httpx.Response(202, headers={"X-Message-Id": "msg-1"})

    monkeypatch.setattr(app_modules.sendgrid_client, "_TRANSPORT", httpx.MockTransport(sendgrid))
    auth = app_modules.auth
    auth.limiter.reset()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_application(auth, session)), base_url="https://api.actualprice.test"
        ) as client:
            response = await client.post(FORGOT, json={"email": EMAIL}, headers={"X-Real-IP": "198.51.100.250"})
    finally:
        auth.limiter.reset()

    assert response.status_code == 200
    assert events == ["session closed", "e-mail sent"]


# ---------------------------------------------------------------------------
# POST /reset-password on its own
# ---------------------------------------------------------------------------


async def test_a_token_is_used_up_by_a_later_change_of_the_account(api, accounts, app_modules):
    user_id = await accounts.add()
    token = _reset_token(app_modules, user_id)

    await accounts.change_name(user_id, "Changed After The E-mail")

    response = await api.post(RESET, {"token": token, "new_password": NEW_PASSWORD})
    assert (response.status_code, response.json()) == (400, REFUSED)
    assert await accounts.password_is(user_id, OLD_PASSWORD)


async def test_an_inactive_account_cannot_reset_its_password(api, accounts, app_modules):
    user_id = await accounts.add(is_active=False)

    response = await api.post(RESET, {"token": _reset_token(app_modules, user_id), "new_password": NEW_PASSWORD})

    assert (response.status_code, response.json()) == (400, REFUSED)
    assert await accounts.password_is(user_id, OLD_PASSWORD)


async def _emailed_token(api, provider) -> str:
    """The token of the link that POST /forgot-password sends to EMAIL."""
    assert (await api.post(FORGOT, {"email": EMAIL})).status_code == 200
    return _link_and_token(provider.payloads()[-1])[1]


async def test_a_reset_confirms_the_address(api, accounts, provider):
    user_id = await accounts.add()
    token = await _emailed_token(api, provider)
    assert (await accounts.get(user_id)).email_verified_at is None

    response = await api.post(RESET, {"token": token, "new_password": NEW_PASSWORD})

    assert response.status_code == 200
    confirmed = (await accounts.get(user_id)).email_verified_at
    assert timedelta(0) <= datetime.now(UTC) - confirmed < timedelta(minutes=5)


async def test_a_link_to_an_address_the_account_no_longer_has(api, accounts, app_modules, database, provider):
    """
    users.updated_at is taken before the change of the address is stored, which may wait for a lock.
    A link sent to the old address meanwhile is newer than it, and passed for one to the new address.
    """
    user_id = await accounts.add()
    token = await _emailed_token(api, provider)
    change = {"email": "another.mailbox@example.net", "updated_at": AN_HOUR_AGO}
    async with database() as session:
        await session.execute(update(app_modules.User).where(app_modules.User.id == user_id).values(**change))
        await session.commit()

    response = await api.post(RESET, {"token": token, "new_password": NEW_PASSWORD})

    assert (response.status_code, response.json()) == (400, REFUSED)
    assert await accounts.password_is(user_id, OLD_PASSWORD)
    assert (await accounts.get(user_id)).email_verified_at is None


async def test_a_reset_that_cannot_be_made_confirms_nothing(api, accounts, provider, session_store, monkeypatch):
    user_id = await accounts.add()
    token = await _emailed_token(api, provider)

    async def unreachable(*_args, **_kwargs):
        raise ConnectionError("no Redis")

    monkeypatch.setattr(session_store, "set", unreachable)
    assert (await api.post(RESET, {"token": token, "new_password": NEW_PASSWORD})).status_code == 503

    assert (await accounts.get(user_id)).email_verified_at is None


async def test_a_link_sent_before_it_named_the_address_still_resets(api, accounts, app_modules):
    user_id = await accounts.add()

    response = await api.post(RESET, {"token": _reset_token(app_modules, user_id), "new_password": NEW_PASSWORD})

    assert response.status_code == 200
    assert (await accounts.get(user_id)).email_verified_at is None


def _tokens_that_are_refused(modules, user_id) -> dict[str, str]:
    security = modules.security
    now = datetime.now(UTC)
    claims = {"sub": str(user_id), "type": "reset"}
    return {
        "an access token": security.create_access_token({"sub": str(user_id), "role": "USER"}),
        "a refresh token": security.create_refresh_token({"sub": str(user_id), "role": "USER"}),
        "an expired reset token": jwt.encode(
            {**claims, "iat": now - timedelta(minutes=40), "exp": now - timedelta(minutes=10)},
            security.SECRET_KEY,
            algorithm=security.ALGORITHM,
        ),
        "a reset token without iat": jwt.encode(
            {**claims, "exp": now + timedelta(minutes=30)}, security.SECRET_KEY, algorithm=security.ALGORITHM
        ),
        "a reset token signed with another key": jwt.encode(
            {**claims, "iat": now, "exp": now + timedelta(minutes=30)},
            "another-secret-key-of-at-least-32-characters",
            algorithm=security.ALGORITHM,
        ),
        "a reset token for nobody": security.create_reset_token(str(uuid.UUID(int=0))),
        "a reset token for an account that does not exist": security.create_reset_token(str(uuid.uuid4())),
        "a reset token for no id": security.create_reset_token("not-a-uuid"),
        "not a token": "not-a-token",
    }


async def test_every_other_token_is_refused_with_a_400(api, accounts, app_modules, session_store):
    user_id = await accounts.add()

    answers = {}
    for what, token in _tokens_that_are_refused(app_modules, user_id).items():
        response = await api.post(RESET, {"token": token, "new_password": NEW_PASSWORD})
        answers[what] = response.status_code

    assert answers == dict.fromkeys(answers, 400)  # never 401: see the module docstring
    assert session_store.written == []  # a refused token ends no session
    assert await accounts.password_is(user_id, OLD_PASSWORD)


@pytest.mark.parametrize(
    ("new_password", "status"),
    [(LONG[:7], 422), (LONG[:8], 200), (LONG[:128], 200), (LONG[:129], 422), (LONG[:5000], 422)],
    ids=["7", "8", "128", "129", "5000"],
)
async def test_the_new_password_is_8_to_128_characters(api, accounts, app_modules, new_password, status):
    user_id = await accounts.add()

    response = await api.post(RESET, {"token": _reset_token(app_modules, user_id), "new_password": new_password})

    assert response.status_code == status
    assert await accounts.password_is(user_id, new_password if status == 200 else OLD_PASSWORD)


def test_a_reset_request_keeps_its_token_and_password_out_of_its_repr(app_modules):
    """
    An error event carries the frame variables of the request, and Sentry's scrubber filters a
    variable by its name only: `payload`, the body of POST /reset-password, goes out as its repr.
    """
    token = "eyJhbGciOiJIUzI1NiJ9.reset-token-value.c2lnbmF0dXJl"
    payload = app_modules.auth.ResetPasswordRequest(token=token, new_password=NEW_PASSWORD)

    assert (payload.token, payload.new_password) == (token, NEW_PASSWORD)
    for text in (repr(payload), str(payload)):
        assert "reset-token-value" not in text
        assert NEW_PASSWORD not in text
