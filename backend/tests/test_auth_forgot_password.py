"""
POST /api/v1/auth/forgot-password keeps the reset token to itself, and does the same
work for every address.

The route used to print() the address and the reset token of every active user who
asked for one. The token is a credential: for thirty minutes it lets whoever holds it
set a new password, and the application's stdout is the production log.

What is checked here, against the real route (loaded from its file, behind the real
rate limiter, with only the database session replaced and an httpx.MockTransport in
place of SendGrid, which since BUG-352 receives the reset link of an active account):

  * no token the route signs, no payload or signature of one, nothing that looks like
    a JWT and not the address (in any letter case) reach stdout, stderr, the log, a
    warning or the response, including while the e-mail is sent;
  * an unknown address, an inactive account and an active account get the same answer,
    and the same work before it (BUG-127: when one kind of address takes longer, the
    time an answer takes tells a caller which addresses have an account): one token
    signed, one line logged at one level, one e-mail task scheduled, and the same
    functions called in the same order;
  * only an active account's log line names it, by user id.

The e-mail itself, the 503 without an e-mail service and the per-address quota are
checked in tests/test_r3_mail_b_forgot_password.py.

The route module is imported from the real settings, like tests/test_api_health.py
does: run with test values in the environment and without backend/.env, as CI does.
"""

import base64
import contextlib
import difflib
import gc
import importlib
import importlib.util
import logging
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import BackgroundTasks, FastAPI
from fastapi.testclient import TestClient
from slowapi.errors import RateLimitExceeded

# The first test pays for importing the models, the database layer and the password hasher.
pytestmark = pytest.mark.timeout(180)

AUTH_ROUTES = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "auth.py"
URL = "/api/v1/auth/forgot-password"

ACTIVE = "active.user@example.com"
INACTIVE = "inactive.user@example.com"
UNKNOWN = "nobody@example.com"
NOBODY = "00000000-0000-0000-0000-000000000000"  # what the route signs when there is no account to sign for

JWT = re.compile(r"eyJ[\w-]+\.[\w-]+\.[\w-]+")


# ---------------------------------------------------------------------------
# The real route, not other test files' stand-ins
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: the route is loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: the route is loaded on the real core.logging."""


# Everything first-party except the models.* table modules: a SQLModel table can be
# defined only once per process, so the table modules that are already imported are reused.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {
        name: module
        for name, module in sys.modules.items()
        if name.split(".", 1)[0] in _APPLICATION_PACKAGES or name == "models"
    }


@pytest.fixture(scope="module")
def auth_routes():
    """
    api/v1/routes/auth.py, loaded straight from its file on freshly imported application
    modules (the approach of tests/test_api_health.py: the copies other test files left
    in sys.modules may have been imported under their stand-ins). Importing it as
    api.v1.routes.auth would run the package __init__ first, which imports every router.
    """
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost. Not
        # here, whatever the environment says: without Redis it uses its memory store.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            importlib.import_module("core.rate_limit")
        spec = importlib.util.spec_from_file_location("forgot_password_auth_routes", AUTH_ROUTES)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


class _Result:
    """What session.execute() returns, as far as the route uses it: .scalars().first()."""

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

    async def execute(self, statement):
        email = statement.whereclause.right.value  # select(User).where(User.email == <email>)
        return _Result(self.by_email.get(email))


@pytest.fixture
def users():
    return _Users(
        SimpleNamespace(id=uuid.uuid4(), email=ACTIVE, is_active=True),
        SimpleNamespace(id=uuid.uuid4(), email=INACTIVE, is_active=False),
    )


@pytest.fixture
def mail(auth_routes, monkeypatch):
    """
    Reset e-mails can be sent (BUG-352: without an e-mail service the route answers 503):
    SendGrid configured with test values, a deployed frontend to link to, and the requests
    to SendGrid's API answered by an httpx.MockTransport. Returns the requests it received.
    """
    settings = importlib.import_module("core.config").settings
    monkeypatch.setattr(settings, "SENDGRID_API_KEY", "SG.test-key-never-real")
    monkeypatch.setattr(settings, "SENDGRID_FROM_EMAIL", "no-reply@actualprice.test")
    monkeypatch.setattr(settings, "FRONTEND_URL", "https://app.actualprice.test")
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    sent: list[httpx.Request] = []

    def sendgrid(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(202, headers={"X-Message-Id": "msg-1"})

    sendgrid_client = importlib.import_module("services.notification.sendgrid_client")
    monkeypatch.setattr(sendgrid_client, "_TRANSPORT", httpx.MockTransport(sendgrid))
    return sent


@pytest.fixture
def client(auth_routes, users, mail):
    app = FastAPI(title="Test - forgot password")
    app.state.limiter = auth_routes.limiter
    app.add_exception_handler(RateLimitExceeded, importlib.import_module("core.rate_limit").rate_limit_exceeded_handler)
    app.include_router(auth_routes.router, prefix="/api/v1")
    app.dependency_overrides[auth_routes.get_session] = lambda: users

    auth_routes.limiter.reset()  # 3 requests a minute: every test starts from none
    yield TestClient(app)
    auth_routes.limiter.reset()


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


def _all_of(record: logging.LogRecord) -> str:
    """The rendered message and every attribute of the record (arguments, extra fields)."""
    return f"{record.getMessage()} {vars(record)!r}"


def _secret_forms(token: str) -> dict[str, str]:
    """
    The token, and the parts of it that must not get out either. The header is the same
    in every token. The payload holds the user id and the times. The signature is the
    one part that cannot be rebuilt from a user id and a log line's timestamp: with it,
    the token can.
    """
    _header, payload, signature = token.split(".")
    raw_signature = base64.urlsafe_b64decode(signature + "=" * (-len(signature) % 4))
    return {
        "the token": token,
        "its payload": payload,
        "its signature": signature,
        "its signature in hex": raw_signature.hex(),
        "its signature in base64": base64.b64encode(raw_signature).decode(),
    }


# ---------------------------------------------------------------------------
# The token stays inside the function
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("address", [ACTIVE, INACTIVE, UNKNOWN])
def test_token_and_address_get_out_nowhere(client, signed, mail, capfd, caplog, recwarn, address):
    caplog.set_level(logging.DEBUG)

    response = client.post(URL, json={"email": address})

    assert response.status_code == 200
    # The e-mail went out (to the provider's stand-in) for the active account: what it
    # logged and printed while sending is in what is checked below.
    assert len(mail) == (1 if address == ACTIVE else 0)
    stdout, stderr = capfd.readouterr()
    written = {
        "stdout": stdout,
        "stderr": stderr,
        "log": "\n".join(_all_of(record) for record in caplog.records),
        "warnings": "\n".join(f"{warning.category.__name__}: {warning.message}" for warning in recwarn),
        "response": response.text + repr(response.headers),
    }
    assert len(signed) == 1  # a token was signed: the checks below are about something
    token = signed[0][1]
    assert JWT.fullmatch(token)
    for where, text in written.items():
        for what, secret in _secret_forms(token).items():
            assert secret not in text, f"{what} is in the {where}"
        assert not JWT.search(text), f"something that looks like a token is in the {where}"
        assert address.lower() not in text.lower(), f"the address is in the {where}"


def test_every_request_is_logged_once_at_one_level_and_only_an_active_account_by_id(client, auth_routes, users, caplog):
    caplog.set_level(logging.DEBUG)
    logged = {}
    for number, address in enumerate((UNKNOWN, INACTIVE, ACTIVE), start=1):
        caplog.clear()
        response = client.post(URL, json={"email": address}, headers={"X-Forwarded-For": f"203.0.113.{number}"})
        assert response.status_code == 200
        logged[address] = [
            (record.levelname, record.getMessage())
            for record in caplog.records
            if record.name == auth_routes.logger.name
        ]

    # One record for each, at one level. A record written for one kind of address only,
    # or one the log level drops for the others, made those answers slower (BUG-127).
    assert {address: [level for level, _message in records] for address, records in logged.items()} == {
        UNKNOWN: ["INFO"],
        INACTIVE: ["INFO"],
        ACTIVE: ["INFO"],
    }
    active_id, inactive_id = str(users.by_email[ACTIVE].id), str(users.by_email[INACTIVE].id)
    assert active_id in logged[ACTIVE][0][1]
    for address in (UNKNOWN, INACTIVE):
        message = logged[address][0][1]
        assert active_id not in message, message
        assert inactive_id not in message, message


# ---------------------------------------------------------------------------
# No way to tell which addresses have an account
# ---------------------------------------------------------------------------


def test_answer_is_the_same_for_unknown_inactive_and_active(client, users, signed):
    answers = {}
    for number, address in enumerate((UNKNOWN, INACTIVE, ACTIVE), start=1):
        # one caller each, so that the three requests do not share a rate-limit budget
        response = client.post(URL, json={"email": address}, headers={"X-Forwarded-For": f"203.0.113.{number}"})
        answers[address] = (response.status_code, response.json(), sorted(response.headers.items()))

    assert answers[ACTIVE][:2] == (200, {"message": "If that email exists, a reset link has been sent"})
    assert answers[UNKNOWN] == answers[ACTIVE]
    assert answers[INACTIVE] == answers[ACTIVE]
    # The same work each time: a token is signed whether or not there is an account to sign it for.
    assert [user_id for user_id, _token in signed] == [NOBODY, NOBODY, str(users.by_email[ACTIVE].id)]


def _calls_made_by(coroutine) -> list[str]:
    """
    Every function the coroutine calls, Python or C, in order, until it returns. The
    database stand-in answers at once, so the route has nothing to wait for: it runs to
    its end in one step, and nothing else (no event loop) is in the record.
    """
    calls: list[str] = []

    def record(frame, event, arg):
        if event == "call":
            code = frame.f_code
            calls.append(f"{code.co_filename}:{code.co_firstlineno} {code.co_qualname}")
        elif event == "c_call":
            calls.append(getattr(arg, "__qualname__", type(arg).__name__))

    collecting, profiler = gc.isenabled(), sys.getprofile()
    gc.disable()  # no garbage collection, so no finaliser of some other object runs in the middle of the record
    sys.setprofile(record)
    try:
        coroutine.send(None)
    except StopIteration:
        pass
    else:
        coroutine.close()
        raise AssertionError(
            "the route waited for something: only the database stand-in is awaited, and it answers at once"
        )
    finally:
        sys.setprofile(profiler)
        if collecting:
            gc.enable()
    return calls


def _always_within_quota(email: str) -> bool:
    return True


def test_every_kind_of_address_gets_the_same_work(auth_routes, users, mail, caplog, monkeypatch):
    """
    BUG-127, without a clock (timings are too noisy for a test): every function and method
    call the route makes is recorded, Python or C, and the three kinds of address must
    make the same calls in the same order. This cannot tell a cheap extra call from a
    costly one, so keep the branches calling the same functions, with different values.
    Not seen: calls to classes (`str(...)`, `bytes(...)`, `list(...)`; sys.setprofile does
    not report them) and work done in the route's own bytecode without any call.

    The per-address e-mail quota is replaced by a stand-in that always allows: the
    in-memory store of the rate limiter starts a timer thread on some calls and not on
    others, whatever the address, which would make the record differ from run to run.
    Its own calls are the same for every address (tests/test_r3_mail_b_reset_email.py).
    """
    caplog.set_level(logging.INFO)  # the log line is written, as it is in production
    monkeypatch.setattr(auth_routes, "reset_mail_quota_ok", _always_within_quota)
    route = auth_routes.forgot_password.__wrapped__  # the function itself, under the rate limiter's wrapper
    requests = {address: auth_routes.ForgotPasswordRequest(email=address) for address in (UNKNOWN, INACTIVE, ACTIVE)}

    def calls_for(address: str) -> list[str]:
        call = route(request=None, payload=requests[address], background_tasks=BackgroundTasks(), session=users)
        return _calls_made_by(call)

    for address in requests:  # the first calls fill caches (logging's, SQLAlchemy's, the JWT library's)
        calls_for(address)
    made = {address: calls_for(address) for address in requests}

    # the record holds the work in question
    assert any(call.endswith(" create_reset_token") for call in made[UNKNOWN]), made[UNKNOWN]
    assert any(call.endswith(" Logger.info") for call in made[UNKNOWN]), made[UNKNOWN]
    assert any(call.endswith(" reset_mail_available") for call in made[UNKNOWN]), made[UNKNOWN]
    assert any(call.endswith(" _always_within_quota") for call in made[UNKNOWN]), made[UNKNOWN]
    assert any(call.endswith(" BackgroundTasks.add_task") for call in made[UNKNOWN]), made[UNKNOWN]
    for address in (INACTIVE, ACTIVE):
        difference = "\n".join(
            difflib.unified_diff(made[UNKNOWN], made[address], "unknown address", address, lineterm="", n=2)
        )
        assert not difference, f"the route does different work for {address}:\n{difference}"
