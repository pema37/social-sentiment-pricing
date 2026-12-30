"""
POST /api/v1/auth/forgot-password e-mails the reset link (BUG-352), and still does the same
work for every address (BUG-127).

Until now the route signed a reset token and threw it away: no e-mail was ever sent, and the
answer claimed one had been. Checked here against the real route (loaded from its file, behind
the real rate limiter, with only the database session replaced), with an httpx.MockTransport in
place of SendGrid (no e-mail is sent):

  * an active account gets one e-mail, with a link whose token resets that account's password;
    an unknown address and an inactive account get none, and all three the same answer;
  * every request schedules the same background task, send_password_reset_email(recipient,
    token), with only the values differing (no recipient without an active account), and the
    answer is complete before the e-mail goes out: the provider's latency cannot tell a caller
    which addresses have an account;
  * when no reset e-mail can be sent (SendGrid not configured, or no usable FRONTEND_URL), every
    address gets the same 503, before the address is even looked up, instead of a claim that a
    link was sent;
  * at most three e-mails in half an hour per address, silently: the fourth request gets the same answer
    and no e-mail; and none at all when the quota cannot be checked;
  * a failed send changes nothing in the answer.

The route module is imported from the real settings, like tests/test_auth_forgot_password.py
does: run with test values in the environment and without backend/.env, as CI does.
"""

import contextlib
import importlib
import importlib.util
import json
import logging
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from slowapi.errors import RateLimitExceeded

# The first test pays for importing the models, the database layer and the password hasher.
pytestmark = pytest.mark.timeout(180)

AUTH_ROUTES = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "auth.py"
URL = "/api/v1/auth/forgot-password"

ACTIVE = "active.user@example.com"
OTHER_ACTIVE = "other.user@example.com"
INACTIVE = "inactive.user@example.com"
UNKNOWN = "nobody@example.com"
NOBODY = "00000000-0000-0000-0000-000000000000"  # what the route signs when there is no account to sign for

SAME_ANSWER = {"message": "If that email exists, a reset link has been sent"}
UNAVAILABLE = "Password reset by e-mail is not available right now. Please contact support."

API_KEY = "SG.test-key-never-real"
FROM_ADDRESS = "no-reply@actualprice.test"
FRONTEND_URL = "https://app.actualprice.test"


# ---------------------------------------------------------------------------
# The real route, not other test files' stand-ins
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: the route is loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: the route is loaded on the real core.logging."""


_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {
        name: module
        for name, module in sys.modules.items()
        if name.split(".", 1)[0] in _APPLICATION_PACKAGES or name == "models"
    }


@pytest.fixture(scope="module")
def auth_routes():
    """api/v1/routes/auth.py, loaded from its file on freshly imported application modules."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            importlib.import_module("core.rate_limit")
        spec = importlib.util.spec_from_file_location("forgot_password_mail_auth_routes", AUTH_ROUTES)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


class _Result:
    def __init__(self, user):
        self._user = user

    def scalars(self):
        return self

    def first(self):
        return self._user


class _Users:
    """Stands in for the database session: answers the route's one query, by address, at once."""

    def __init__(self, *users):
        self.by_email = {user.email: user for user in users}
        self.queries = 0

    async def execute(self, statement):
        self.queries += 1
        email = statement.whereclause.right.value  # select(User).where(User.email == <email>)
        return _Result(self.by_email.get(email))


class _Untouched:
    """Stands in for a session that must not be used at all."""

    def __getattr__(self, name):
        raise AssertionError(f"the database session was used: .{name}")


@pytest.fixture
def users():
    return _Users(
        SimpleNamespace(id=uuid.uuid4(), email=ACTIVE, is_active=True),
        SimpleNamespace(id=uuid.uuid4(), email=OTHER_ACTIVE, is_active=True),
        SimpleNamespace(id=uuid.uuid4(), email=INACTIVE, is_active=False),
    )


@pytest.fixture
def mail_settings(auth_routes, monkeypatch):
    """SendGrid configured and a deployed frontend, on the settings object the route's modules read."""
    settings = importlib.import_module("core.config").settings
    monkeypatch.setattr(settings, "SENDGRID_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "SENDGRID_FROM_EMAIL", FROM_ADDRESS)
    monkeypatch.setattr(settings, "FRONTEND_URL", FRONTEND_URL)
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    return settings


class Provider:
    """Stands in for SendGrid's API: records each request (and `events`) and answers as told."""

    def __init__(self, events=None):
        self.requests: list[httpx.Request] = []
        self.events = events if events is not None else []
        self.answer = lambda request: httpx.Response(202, headers={"X-Message-Id": "msg-1"})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.events.append("e-mail sent")
        return self.answer(request)

    def payloads(self) -> list[dict]:
        return [json.loads(request.content) for request in self.requests]

    def recipients(self) -> list[str]:
        return [payload["personalizations"][0]["to"][0]["email"] for payload in self.payloads()]


@pytest.fixture
def provider(auth_routes, monkeypatch):
    provider = Provider()
    sendgrid_client = importlib.import_module("services.notification.sendgrid_client")
    monkeypatch.setattr(sendgrid_client, "_TRANSPORT", httpx.MockTransport(provider))
    return provider


def _app(auth_routes, session) -> FastAPI:
    app = FastAPI(title="Test - forgot password e-mail")
    app.state.limiter = auth_routes.limiter
    app.add_exception_handler(RateLimitExceeded, importlib.import_module("core.rate_limit").rate_limit_exceeded_handler)
    app.include_router(auth_routes.router, prefix="/api/v1")
    app.dependency_overrides[auth_routes.get_session] = lambda: session
    return app


@pytest.fixture
def make_client(auth_routes):
    auth_routes.limiter.reset()  # the IP limits and the per-address quota: every test starts from none
    yield lambda session: TestClient(_app(auth_routes, session))
    auth_routes.limiter.reset()


@pytest.fixture
def client(make_client, users, mail_settings, provider):
    return make_client(users)


@pytest.fixture
def signed(auth_routes, monkeypatch):
    """(user id, token) for every reset token the route signs during the test, made by the real function."""
    tokens = []
    real = auth_routes.create_reset_token

    def create_reset_token(user_id):
        token = real(user_id)
        tokens.append((user_id, token))
        return token

    monkeypatch.setattr(auth_routes, "create_reset_token", create_reset_token)
    return tokens


def _ask(client, address: str, number: int = 1):
    """One request, from a caller of its own (the IP limit is 3 a minute per caller)."""
    return client.post(URL, json={"email": address}, headers={"X-Real-IP": f"203.0.113.{number}"})


def _link_in(payload: dict) -> str:
    text = next(part["value"] for part in payload["content"] if part["type"] == "text/plain")
    return next(word for word in text.split() if word.startswith(f"{FRONTEND_URL}/reset-password?"))


# ---------------------------------------------------------------------------
# The e-mail
# ---------------------------------------------------------------------------


def test_an_active_account_gets_one_email_with_a_link_that_resets_its_password(client, provider, users, auth_routes):
    response = _ask(client, ACTIVE)

    assert (response.status_code, response.json()) == (200, SAME_ANSWER)
    assert provider.recipients() == [ACTIVE]
    [payload] = provider.payloads()
    assert payload["subject"] == "Reset your ActualPrice password"
    link = _link_in(payload)
    assert urlsplit(link)._replace(query="").geturl() == f"{FRONTEND_URL}/reset-password"
    [token] = parse_qs(urlsplit(link).query)["token"]
    # the token in the link is a reset token for this account, and for nothing else
    assert auth_routes.decode_reset_token(token) == str(users.by_email[ACTIVE].id)
    security = importlib.import_module("core.security")
    assert security.decode_access_token(token) is None
    assert security.decode_refresh_token(token) is None


def test_an_upper_case_address_reaches_the_account_it_names(client, provider):
    response = _ask(client, ACTIVE.upper())

    assert (response.status_code, response.json()) == (200, SAME_ANSWER)
    assert provider.recipients() == [ACTIVE]


@pytest.mark.parametrize("address", [UNKNOWN, INACTIVE])
def test_no_email_without_an_active_account_and_the_same_answer(client, provider, address):
    response = _ask(client, address)

    assert (response.status_code, response.json()) == (200, SAME_ANSWER)
    assert provider.requests == []


def test_a_failed_send_changes_nothing_in_the_answer(client, provider, caplog):
    caplog.set_level(logging.DEBUG)
    provider.answer = lambda request: httpx.Response(500, text="provider failure")

    response = _ask(client, ACTIVE)

    assert (response.status_code, response.json()) == (200, SAME_ANSWER)
    assert provider.recipients() == [ACTIVE]
    assert ACTIVE not in caplog.text
    assert "provider failure" not in caplog.text


# ---------------------------------------------------------------------------
# The same work for every address (BUG-127)
# ---------------------------------------------------------------------------


def test_every_request_schedules_the_same_background_task_with_only_the_values_differing(
    client, users, signed, auth_routes, monkeypatch
):
    scheduled = []

    async def send_password_reset_email(recipient, token):
        scheduled.append((recipient, token))

    monkeypatch.setattr(auth_routes, "send_password_reset_email", send_password_reset_email)

    for number, address in enumerate((UNKNOWN, INACTIVE, ACTIVE), start=1):
        assert (_ask(client, address, number).status_code) == 200

    # one task per request, with a token for who the request signed for; a recipient for the active account only
    assert [recipient for recipient, _token in scheduled] == [None, None, ACTIVE]
    accounts = [NOBODY, NOBODY, str(users.by_email[ACTIVE].id)]
    assert [user_id for user_id, _token in signed] == accounts
    assert [auth_routes.decode_reset_token(token) for _recipient, token in scheduled] == accounts
    # each token names the address asked for (BUG-914), a hash of it, whether it has an account or not
    claims = [importlib.import_module("core.security").jwt.get_unverified_claims(token) for _, token in scheduled]
    assert [sorted(names) for names in claims] == [["adr", "exp", "iat", "sub", "type"]] * 3
    assert len({names["adr"] for names in claims}) == 3


async def test_the_answer_is_complete_before_the_email_goes_out(auth_routes, users, mail_settings, monkeypatch):
    """
    Starlette runs a background task after the response's last body message: how long the provider
    takes is never part of the answer, for any address.
    """
    events: list[str] = []
    provider = Provider(events)
    sendgrid_client = importlib.import_module("services.notification.sendgrid_client")
    monkeypatch.setattr(sendgrid_client, "_TRANSPORT", httpx.MockTransport(provider))
    auth_routes.limiter.reset()
    app = _app(auth_routes, users)
    body = json.dumps({"email": ACTIVE}).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "https",
        "path": URL,
        "raw_path": URL.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"api.actualprice.test"), (b"content-type", b"application/json")],
        "client": ("203.0.113.50", 40000),
        "server": ("api.actualprice.test", 443),
    }
    received = False

    async def receive():
        nonlocal received
        if received:
            return {"type": "http.disconnect"}
        received = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            events.append(f"answer started ({message['status']})")
        elif message["type"] == "http.response.body" and not message.get("more_body", False):
            events.append("answer complete")

    try:
        await app(scope, receive, send)
    finally:
        auth_routes.limiter.reset()

    assert events == ["answer started (200)", "answer complete", "e-mail sent"]


# ---------------------------------------------------------------------------
# No e-mail service: the same 503 for everyone
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("SENDGRID_API_KEY", None),
        ("SENDGRID_FROM_EMAIL", None),
        ("FRONTEND_URL", "http://localhost:3000"),  # the setting's default
        ("FRONTEND_URL", "http://app.actualprice.test"),
    ],
    ids=["no API key", "no From address", "frontend on localhost", "frontend over http"],
)
def test_without_an_email_service_every_address_gets_the_same_503_before_any_lookup(
    make_client, mail_settings, provider, signed, monkeypatch, setting, value
):
    monkeypatch.setattr(mail_settings, setting, value)
    client = make_client(_Untouched())

    answers = {}
    for number, address in enumerate((UNKNOWN, INACTIVE, ACTIVE), start=1):
        response = _ask(client, address, number)
        body = response.json()
        assert body.pop("correlation_id")  # the request's own
        answers[address] = (response.status_code, body)

    assert answers[ACTIVE] == (503, {"detail": UNAVAILABLE, "error": UNAVAILABLE, "status_code": 503})
    assert answers[UNKNOWN] == answers[ACTIVE]
    assert answers[INACTIVE] == answers[ACTIVE]
    assert signed == []  # nothing signed: the route stopped before the address was looked at
    assert provider.requests == []


# ---------------------------------------------------------------------------
# The quota: three e-mails in half an hour per address, silently
# ---------------------------------------------------------------------------


def test_the_fourth_request_in_an_hour_for_an_address_gets_the_same_answer_and_no_email(client, provider):
    answers = [_ask(client, ACTIVE, number) for number in range(1, 5)]  # four callers: under every IP limit

    assert [(answer.status_code, answer.json()) for answer in answers] == [(200, SAME_ANSWER)] * 4
    assert provider.recipients() == [ACTIVE] * 3

    # another address has its own three; the same address in capitals has none left
    assert _ask(client, OTHER_ACTIVE, 5).status_code == 200
    assert _ask(client, ACTIVE.upper(), 6).status_code == 200
    assert provider.recipients() == [ACTIVE] * 3 + [OTHER_ACTIVE]


def test_the_quota_is_counted_for_every_address_alike(client, provider, auth_routes):
    """An unknown address uses up its quota too: the quota's store cannot tell who has an account."""
    for number in range(1, 4):
        _ask(client, UNKNOWN, number)

    storage = auth_routes.limiter._storage.storage
    counts = {key: count for key, count in storage.items() if "pwreset-mail" in key}
    assert list(counts.values()) == [3]
    assert all(UNKNOWN not in key and "nobody" not in key for key in storage)


def test_no_email_when_the_quota_cannot_be_checked_and_the_same_answer(client, provider, auth_routes, monkeypatch):
    monkeypatch.setattr(auth_routes, "reset_mail_quota_ok", lambda email: False)

    response = _ask(client, ACTIVE)

    assert (response.status_code, response.json()) == (200, SAME_ANSWER)
    assert provider.requests == []
