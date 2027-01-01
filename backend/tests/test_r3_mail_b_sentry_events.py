"""
What main.py's application sends to Sentry: nothing a visitor typed and no secret of a request.

Until 2026-12-15 the SDK's FastAPI integration put the JSON or form body of every request
on every error event and on every sampled transaction (max_request_body_size was "medium";
send_default_pii=False does not turn that off). Its scrubber filters whole key names at the
top level only: "password" and "token", not new_password, refresh_token or email. And an
error event carried the local variables of every frame, FastAPI's own copies of the body
among them. A sampled transaction of a successful POST /auth/reset-password held the new
password, a failing one sent the new password and the reset token, a login sent the
address. The query string went out as it came, apart from its token parameters: the OAuth
callback's code, state and hmac, Shopify's session parameter, the billing return's state
(BUG-500). core/sentry.py now sends none of it:

  * POST /auth/reset-password, both logins and POST /auth/refresh: the sampled transaction
    carries no request body, and nothing of what was sent in it;
  * an exception raised in a route: no error event carries a frame's variables or the
    request body (BUG-497), and the events still say what went wrong, where, and for which
    request;
  * the OAuth callback, the install route, the billing return, and an error on a request
    with such a query string: code, state, hmac and session are redacted, an address in a
    query string too, and the shop's own parameters stay;
  * the query string of an outgoing request (the search providers pass their API key in
    it) is in no span and in no breadcrumb, nor is the path of its address, where a webhook
    has its secret (BUG-1015);
  * core.sentry.capture_exception and capture_message attach their context to that one
    event, as before, without the SDK's deprecated push_scope.

And the tests this file began with (BUG-352): while SendGrid or FRONTEND_URL is not
configured, POST /auth/forgot-password answers 503 for every address. It raised that 503
as an HTTPException, and in production every request then sent two error events to
Sentry: the SDK's FastAPI integration reports every raised 5xx, and main.py's
HTTPException handler logs every 5xx at ERROR, which the SDK's logging integration reports
as well. Now the route answers the 503 without raising it, and logs a warning that names
no address.

The application is main.py's, built from the real modules, with Sentry started by
core.sentry.configure_sentry() the way main.py starts it: at import, before the routers
are added, so that the SDK's integrations wrap every route. Every transaction is sampled
here (SENTRY_TRACES_SAMPLE_RATE 1.0; the default samples one in ten). The transport only
records: nothing is sent. Run with test values in the environment and without
backend/.env, as CI does.
"""

import contextlib
import http.client
import importlib
import importlib.util
import io
import logging
import sys
import time
import uuid
import warnings
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
import sentry_sdk
import structlog
from fastapi.testclient import TestClient
from sentry_sdk.transport import Transport

# The first test pays for importing the whole application.
pytestmark = pytest.mark.timeout(300)

URL = "/api/v1/auth/forgot-password"
RESET = "/api/v1/auth/reset-password"
LOGIN = "/api/v1/auth/login"
FORM_LOGIN = "/api/v1/auth/login/oauth"
REFRESH = "/api/v1/auth/refresh"
OAUTH_CALLBACK = "/api/v1/integrations/oauth/callback"
SHOPIFY_INSTALL = "/api/v1/integrations/shopify/install"
BILLING_RETURN = "/api/v1/integrations/shopify/billing/callback"
PRICE_CHECK = "/api/v1/audit/price-check/stream"

ADDRESS = "visitor.typed.this@example.com"
PASSWORD = "the-password-typed-1"
NEW_PASSWORD = "the-new-password-2"
# The shape of a JWT; no key signed it.
REFRESH_TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ2aXNpdG9yIn0.bm90LWEtc2lnbmF0dXJl"
ID_TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJkZXN0Ijoic2hvcCJ9.bm90LWEtc2lnbmF0dXJl"
UNAVAILABLE = "Password reset by e-mail is not available right now. Please contact support."

# What Shopify sends with its redirects, and what this API signs: values made up here.
CODE = "c0de0a7hc0de0a7hc0de0a7hc0de0a7h"
STATE = "st4te-Zm9vYmFyYmF6cXV4LXN0YXRl"
HMAC = "4a7f00d5b1f2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c"
SESSION = "5e5510n0123456789abcdef0123456789abcdef0123456789abcdef012345678"
SHOP = "example-shop.myshopify.com"
HOST = "YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvZXhhbXBsZS1zaG9w"
TIMESTAMP = str(int(time.time()))
REDACTED = "[REDACTED]"  # core.logging.REDACTED

# A DSN that names no reachable host: the recording transport below sends nothing anyway.
FAKE_DSN = "https://public-key@sentry.invalid/1"


# ---------------------------------------------------------------------------
# main.py's application, with Sentry recording instead of sending
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: the application is built on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: the application is built on the real core.logging."""


class Recorder(Transport):
    """A Sentry transport that keeps every envelope the SDK would send, and sends nothing."""

    def __init__(self, options=None):
        super().__init__(options)
        self.envelopes = []

    def capture_envelope(self, envelope) -> None:
        self.envelopes.append(envelope)

    def errors(self) -> list[dict]:
        """The error events (not transactions or sessions) among the envelopes."""
        return [event for envelope in self.envelopes if (event := envelope.get_event()) is not None]

    def transactions(self) -> list[dict]:
        """The transactions among the envelopes."""
        return [event for envelope in self.envelopes if (event := envelope.get_transaction_event()) is not None]

    def text(self) -> str:
        """Everything recorded, as it would have been sent."""
        return "\n".join(envelope.serialize().decode("utf-8", "replace") for envelope in self.envelopes)


_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {
        name: module
        for name, module in sys.modules.items()
        if name.split(".", 1)[0] in _APPLICATION_PACKAGES or name == "models"
    }


@pytest.fixture(scope="module")
def production():
    """
    main.py's application, imported from disk on freshly imported application modules (the
    approach of tests/test_api_health.py), with a Sentry DSN set so that configure_sentry()
    starts the SDK, on a recording transport. Importing main.py also configures logging: the
    root logger is put back at once, structlog when this file is done, and the SDK's client
    is closed and taken away.
    """
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    root_logger = logging.getLogger()
    handlers, level = list(root_logger.handlers), root_logger.level
    structlog_config = structlog.get_config() if structlog.is_configured() else None
    recorder = Recorder({"dsn": FAKE_DSN})
    real_init = sentry_sdk.init

    def init(*args, **kwargs):
        kwargs["transport"] = recorder  # every other option as core.sentry passes it
        return real_init(*args, **kwargs)

    try:
        settings = importlib.import_module("core.config").settings
        settings.SENTRY_DSN = FAKE_DSN
        settings.SENTRY_TRACES_SAMPLE_RATE = 1.0  # every request's transaction is recorded
        settings.SENTRY_PROFILES_SAMPLE_RATE = 0.0
        try:
            with contextlib.ExitStack() as stack:
                stack.enter_context(patch.object(sentry_sdk, "init", init))
                if importlib.util.find_spec("redis") is not None:
                    stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
                main = importlib.import_module("main")  # configure_sentry() runs before the routers are added
        finally:
            root_logger.handlers[:] = handlers
            root_logger.setLevel(level)
        assert sentry_sdk.get_client().transport is recorder, "configure_sentry() did not start the SDK"
        yield SimpleNamespace(
            app=main.app,
            settings=settings,
            recorder=recorder,
            get_session=importlib.import_module("db.session").get_session,
            security=importlib.import_module("core.security"),
            sentry=importlib.import_module("core.sentry"),
        )
    finally:
        sentry_sdk.get_client().close()
        sentry_sdk.get_global_scope().set_client(None)
        if structlog_config is None:
            structlog.reset_defaults()
        else:
            structlog.configure(**structlog_config)
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


class _Untouched:
    """Stands in for a database session that must not be used at all."""

    def __getattr__(self, name):
        raise AssertionError(f"the database session was used: .{name}")


class _DatabaseGone:
    """Stands in for a database session whose server went away."""

    async def execute(self, statement):
        raise RuntimeError("database went away")


class _NoSuchAccount:
    """Stands in for a database session that finds no row."""

    async def commit(self) -> None:
        """Whoever waits for the turn of a password gives the connection back (auth.password_turn)."""

    async def execute(self, statement):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: None))


class _OneAccount:
    """Stands in for a database session that holds one active account; its commit of a change can fail."""

    def __init__(self, commit_fails: bool = False):
        self.account = SimpleNamespace(id=uuid.uuid4(), is_active=True, updated_at=None, hashed_password="not-a-hash")
        self.commit_fails = commit_fails
        self.changed = self.committed = False

    async def get(self, model, key):
        return self.account if key == self.account.id else None

    async def refresh(self, instance, **options) -> None:
        pass

    def add(self, instance) -> None:
        self.changed = True

    async def commit(self) -> None:
        if self.commit_fails and self.changed:
            raise RuntimeError("database went away")
        self.committed = self.changed


def _forget_breadcrumbs() -> None:
    """
    The test client is an httpx client, and the SDK leaves a breadcrumb for every request
    an httpx client sends: without this, each test's events would carry the requests of the
    tests before it.
    """
    sentry_sdk.get_current_scope().clear_breadcrumbs()
    sentry_sdk.get_isolation_scope().clear_breadcrumbs()


@pytest.fixture
def send(production):
    """
    Send one request to the application, with `session` in place of the database (one that
    must not be used, unless given); Sentry's record starts empty.
    """
    production.app.state.limiter.reset()  # every test starts with the full budget of every limit
    callers = iter(range(1, 200))

    def send(method: str, url: str, session=None, **request):
        database = _Untouched() if session is None else session
        production.app.dependency_overrides[production.get_session] = lambda: database
        _forget_breadcrumbs()
        production.recorder.envelopes.clear()
        client = TestClient(production.app, raise_server_exceptions=False)
        # a caller of its own each time: the tightest limit is 3 requests a minute per caller
        headers = {"X-Real-IP": f"203.0.113.{next(callers)}"}
        response = client.request(method, url, headers=headers, follow_redirects=False, **request)
        sentry_sdk.flush()
        return response

    yield send
    production.app.dependency_overrides.clear()
    production.app.state.limiter.reset()


@pytest.fixture
def ask(send):
    """POST /forgot-password with `session` in place of the database; Sentry's record starts empty."""

    def ask(session, address: str = ADDRESS):
        return send("POST", URL, session, json={"email": address})

    return ask


@pytest.fixture
def reset_mail_configured(production, monkeypatch):
    """SendGrid and the frontend's address are configured: a reset e-mail could be sent."""
    monkeypatch.setattr(production.settings, "SENDGRID_API_KEY", "SG.test-key-never-real")
    monkeypatch.setattr(production.settings, "SENDGRID_FROM_EMAIL", "no-reply@actualprice.test")
    monkeypatch.setattr(production.settings, "FRONTEND_URL", "https://app.actualprice.test")


@pytest.fixture
def session_store(production, monkeypatch):
    """Redis, in memory: a reset records there that it ended the account's sessions, and is a 503 without it."""

    class InMemory:
        async def set(self, name, value, ex=None):
            return True

    monkeypatch.setattr(importlib.import_module("core.token_revocation"), "_get_client", InMemory)


def _frames(event: dict) -> list[dict]:
    """Every stack frame of an event, wherever it has a list of them."""
    found = []

    def walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "frames" and isinstance(value, list):
                    found.extend(frame for frame in value if isinstance(frame, dict))
                else:
                    walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(event)
    return found


def _raised(events: list[dict]) -> set:
    """The types of the exceptions the events report."""
    return {value.get("type") for event in events for value in (event.get("exception") or {}).get("values", [])}


# ---------------------------------------------------------------------------
# No e-mail service: an answer for the visitor, nothing for Sentry
# ---------------------------------------------------------------------------


def test_without_an_email_service_the_503_sends_no_error_event_to_sentry(production, ask, monkeypatch, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(production.settings, "SENDGRID_API_KEY", None)

    response = ask(_Untouched())

    assert response.status_code == 503
    assert response.json()["detail"] == UNAVAILABLE
    # (logger, exception types) of each error event: none at all
    assert [
        (event.get("logger"), [value.get("type") for value in (event.get("exception") or {}).get("values", [])])
        for event in production.recorder.errors()
    ] == []
    # ... and the request's transaction, which is recorded, does not hold the address either
    assert len(production.recorder.transactions()) == 1
    assert ADDRESS not in production.recorder.text()
    # Whoever runs the service can still tell why: one warning, which names no address.
    warnings_logged = [
        record.getMessage()
        for record in caplog.records
        if record.name == "api.v1.routes.auth" and record.levelno == logging.WARNING
    ]
    assert len(warnings_logged) == 1 and "not configured" in warnings_logged[0], warnings_logged
    stdout, stderr = capfd.readouterr()
    for where, text in {"log": caplog.text, "stdout": stdout, "stderr": stderr}.items():
        assert ADDRESS not in text, f"the address is in the {where}"


@pytest.mark.usefixtures("reset_mail_configured")
def test_the_recorder_does_see_what_goes_wrong_in_the_route(production, ask):
    """The check above is about something: an error in the same route does reach the recorder, once (BUG-834)."""
    response = ask(_DatabaseGone())

    assert response.status_code == 500
    [event] = production.recorder.errors()
    assert "RuntimeError" in _raised([event])
    assert event["extra"]["correlation_id"] == response.json()["correlation_id"]


@pytest.mark.usefixtures("reset_mail_configured")
def test_a_failing_forgot_password_sends_no_address(production, ask):
    """The error is reported (the test above), and the address typed is in none of its events."""
    response = ask(_DatabaseGone())

    assert response.status_code == 500
    assert len(production.recorder.errors()) >= 1
    assert len(production.recorder.transactions()) == 1
    assert ADDRESS not in production.recorder.text()


# ---------------------------------------------------------------------------
# No request body, on any event or transaction
# ---------------------------------------------------------------------------


def _the_transaction(production, url: str) -> dict:
    """The one transaction recorded, which is the request's to `url`."""
    [transaction] = production.recorder.transactions()
    assert transaction["request"]["method"] in ("GET", "POST")
    assert transaction["request"]["url"].endswith(url)
    return transaction


def test_a_health_check_is_not_among_the_transactions(production, send):
    """Whoever watches the application asks for it all day (BUG-1136)."""
    assert send("GET", "/health/live", _Untouched()).status_code == 200

    assert production.recorder.transactions() == []


@pytest.mark.usefixtures("session_store")
def test_a_sampled_transaction_of_a_password_reset_carries_no_request_body(production, send):
    database = _OneAccount()
    token = production.security.create_reset_token(str(database.account.id))

    response = send("POST", RESET, database, json={"token": token, "new_password": NEW_PASSWORD})

    assert response.status_code == 200, response.text
    assert database.committed  # the reset went through: this is the transaction of a successful one
    transaction = _the_transaction(production, RESET)
    assert "data" not in transaction["request"]
    recorded = production.recorder.text()
    assert NEW_PASSWORD not in recorded
    assert token not in recorded


@pytest.mark.parametrize(
    ("url", "body"),
    [
        (LOGIN, {"json": {"email": ADDRESS, "password": PASSWORD}}),
        (FORM_LOGIN, {"data": {"username": ADDRESS, "password": PASSWORD}}),
    ],
    ids=["json", "form"],
)
def test_a_sampled_transaction_of_a_login_carries_no_request_body(production, send, url, body):
    response = send("POST", url, _NoSuchAccount(), **body)

    assert response.status_code == 401
    transaction = _the_transaction(production, url)
    assert "data" not in transaction["request"]
    recorded = production.recorder.text()
    assert ADDRESS not in recorded
    assert PASSWORD not in recorded


def test_a_refresh_token_sent_in_the_body_is_not_in_the_transaction(production, send):
    """The SDK's scrubber knows "token", not "refresh_token": the body went out with the token in it."""
    response = send("POST", REFRESH, json={"refresh_token": REFRESH_TOKEN})

    assert response.status_code < 500
    transaction = _the_transaction(production, REFRESH)
    assert "data" not in transaction["request"]
    assert REFRESH_TOKEN not in production.recorder.text()


# ---------------------------------------------------------------------------
# An exception in a route: reported, without what the request and the frames held
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("session_store")
def test_an_exception_in_a_route_sends_no_frame_variables_and_no_request_body(production, send):
    database = _OneAccount(commit_fails=True)
    token = production.security.create_reset_token(str(database.account.id))

    response = send("POST", RESET, database, json={"token": token, "new_password": NEW_PASSWORD})

    assert response.status_code == 500
    events = production.recorder.errors()
    assert "RuntimeError" in _raised(events)
    # The stack trace is there, and says where: every frame without its variables.
    frames = [frame for event in events for frame in _frames(event)]
    assert "reset_password" in {frame.get("function") for frame in frames}
    assert [frame for frame in frames if "vars" in frame] == []
    # No event and no transaction holds the body, or anything that was in it.
    reported = [*events, _the_transaction(production, RESET)]
    assert ["data" in event["request"] for event in reported] == [False] * len(reported)
    recorded = production.recorder.text()
    assert NEW_PASSWORD not in recorded
    assert token not in recorded
    # main.py's handler still reports the exception with the request's path (capture_exception).
    assert RESET in {(event.get("extra") or {}).get("path") for event in events}


@pytest.mark.usefixtures("reset_mail_configured")
def test_an_exception_in_a_route_is_reported_once(production, ask):
    """The application answers it itself (BUG-1124), with one report; its two log lines make no event (BUG-834)."""
    response = ask(_DatabaseGone())

    assert response.status_code == 500
    [event] = production.recorder.errors()
    assert event.get("logger") is None and "RuntimeError" in _raised([event])
    assert _the_transaction(production, URL)["contexts"]["trace"]["status"] == "internal_error"


# ---------------------------------------------------------------------------
# The query string: code, state, hmac and session redacted, like tokens
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "parameters", "query_string"),
    [
        (
            OAUTH_CALLBACK,
            {"code": CODE, "hmac": HMAC, "host": HOST, "shop": SHOP, "state": STATE, "timestamp": TIMESTAMP},
            f"code={REDACTED}&hmac={REDACTED}&host={HOST}&shop={SHOP}&state={REDACTED}&timestamp={TIMESTAMP}",
        ),
        (
            SHOPIFY_INSTALL,
            {
                "embedded": "1",
                "hmac": HMAC,
                "host": HOST,
                "id_token": ID_TOKEN,
                "locale": "en",
                "session": SESSION,
                "shop": SHOP,
                "timestamp": TIMESTAMP,
            },
            f"embedded=1&hmac={REDACTED}&host={HOST}&id_token={REDACTED}&locale=en"
            f"&session={REDACTED}&shop={SHOP}&timestamp={TIMESTAMP}",
        ),
        (
            BILLING_RETURN,
            {"charge_id": "12345", "shop": SHOP, "state": STATE},
            f"charge_id=12345&shop={SHOP}&state={REDACTED}",
        ),
    ],
    ids=["oauth-callback", "install", "billing-return"],
)
def test_the_secrets_of_a_shopify_redirect_are_redacted_in_the_query_string(
    production, send, url, parameters, query_string
):
    """
    The parameters are not Shopify's (the hmac does not verify, the state was never signed):
    the routes refuse or forward the request before they read, write or send anything, and
    its transaction is recorded all the same.
    """
    response = send("GET", url, params=parameters)

    assert response.status_code < 500
    transaction = _the_transaction(production, url)
    assert transaction["request"]["query_string"] == query_string
    recorded = production.recorder.text()
    for secret in (CODE, STATE, HMAC, SESSION, ID_TOKEN):
        assert secret not in recorded


@pytest.mark.usefixtures("reset_mail_configured")
def test_an_error_on_a_request_with_an_oauth_callbacks_query_string_has_it_redacted(production, send):
    """The error event of a request carries its query string, and so does its transaction."""
    parameters = {"code": CODE, "hmac": HMAC, "shop": SHOP, "state": STATE}

    response = send("POST", URL, _DatabaseGone(), params=parameters, json={"email": ADDRESS})

    assert response.status_code == 500
    events = production.recorder.errors()
    assert "RuntimeError" in _raised(events)
    reported = [*events, _the_transaction(production, URL)]
    assert {event["request"]["query_string"] for event in reported} == {
        f"code={REDACTED}&hmac={REDACTED}&shop={SHOP}&state={REDACTED}"
    }
    recorded = production.recorder.text()
    for secret in (CODE, STATE, HMAC):
        assert secret not in recorded


def test_an_address_in_the_query_string_is_redacted(production, send):
    """
    GET /audit/price-check/stream takes the visitor's address as a query parameter. Without
    its store_url the request is refused before the route runs (422): nothing is scanned.
    """
    response = send("GET", PRICE_CHECK, params={"email": ADDRESS, "category": "shoes"})

    assert response.status_code == 422
    transaction = _the_transaction(production, PRICE_CHECK)
    assert transaction["request"]["query_string"] == f"email={REDACTED}&category=shoes"
    assert ADDRESS not in production.recorder.text()


# ---------------------------------------------------------------------------
# An outgoing request: its query string stays here
# ---------------------------------------------------------------------------


def test_the_query_string_of_an_outgoing_request_is_not_sent(production):
    """
    The SDK records every request an httpx client sends as a span of the transaction and as
    a breadcrumb of later events, with its query string, where the search providers
    (services/competitor_matching/providers) put their API key.
    """
    serpapi_key, google_key = "serpapi-key-0123456789abcdef", "google-key-0123456789abcdef"
    _forget_breadcrumbs()
    production.recorder.envelopes.clear()

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"shopping_results": []})

    with sentry_sdk.start_transaction(op="task", name="competitor search"):
        with httpx.Client(transport=httpx.MockTransport(answer)) as client:  # no socket is opened
            client.get("https://serpapi.invalid/search.json", params={"q": "red shoes", "api_key": serpapi_key})
            client.get("https://customsearch.invalid/v1", params={"key": google_key, "q": "red shoes"})
        sentry_sdk.capture_message("the search went wrong", level="error")
    sentry_sdk.flush()

    [transaction] = production.recorder.transactions()
    spans = [span for span in transaction["spans"] if span.get("op") == "http.client"]
    assert [span["description"] for span in spans] == [
        "GET https://serpapi.invalid",
        "GET https://customsearch.invalid",
    ]
    assert not any("http.query" in span["data"] for span in spans)
    [event] = production.recorder.errors()
    breadcrumbs = [crumb for crumb in event["breadcrumbs"]["values"] if crumb.get("type") == "http"]
    assert [crumb["data"]["url"] for crumb in breadcrumbs] == [
        "https://serpapi.invalid",
        "https://customsearch.invalid",
    ]
    assert not any("http.query" in crumb["data"] for crumb in breadcrumbs)
    recorded = production.recorder.text()
    assert serpapi_key not in recorded
    assert google_key not in recorded


class _AnsweringSocket:
    """Stands in for the socket of an http.client connection: takes anything, answers 200."""

    def sendall(self, data) -> None:
        pass

    def makefile(self, *args, **kwargs):
        return io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")

    def close(self) -> None:
        pass


async def test_the_path_of_an_outgoing_request_is_not_sent(production):
    """BUG-1015, with what the SDK's httpx and http.client integrations record themselves."""
    secret = "T0" + "/B0/" + "webhooksecret0123456789"
    _forget_breadcrumbs()
    production.recorder.envelopes.clear()

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "refusing.invalid":
            sentry_sdk.capture_message("during the request", level="error")  # its trace context is the request's span
            return httpx.Response(404)
        return httpx.Response(200)

    with sentry_sdk.start_transaction(op="task", name="alerts"):
        with httpx.Client(transport=httpx.MockTransport(answer)) as client:
            client.post(f"https://user:{secret[-9:]}@hooks.invalid/services/{secret}?key={secret}#{secret}")
        connection = http.client.HTTPConnection("plain.invalid", 8080)
        connection.sock = _AnsweringSocket()
        connection.request("POST", f"/services/{secret}?key={secret}")
        connection.getresponse().read()
        async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
            try:
                (await client.post(f"https://refusing.invalid/services/{secret}")).raise_for_status()
            except httpx.HTTPStatusError as error:
                assert secret in str(error)
                logging.getLogger("alerts").error("not sent: %s", error)
                production.sentry.capture_exception(error)
    sentry_sdk.flush()

    addresses = ["https://hooks.invalid", "http://plain.invalid:8080", "https://refusing.invalid"]
    [transaction] = production.recorder.transactions()
    spans = [span for span in transaction["spans"] if span.get("op") == "http.client"]
    assert [span["description"] for span in spans] == [f"POST {address}" for address in addresses]
    assert [span["data"]["url"] for span in spans] == addresses
    assert [span["data"]["http.response.status_code"] for span in spans] == [200, 200, 404]

    during, *_, last = production.recorder.errors()
    assert during["contexts"]["trace"]["op"] == "http.client"
    assert during["contexts"]["trace"]["description"] == "POST https://refusing.invalid"
    assert last["exception"]["values"][-1]["type"] == "HTTPStatusError"
    breadcrumbs = [crumb["data"] for crumb in last["breadcrumbs"]["values"] if crumb.get("type") == "http"]
    assert [(data["http.method"], data["url"], data["http.response.status_code"]) for data in breadcrumbs] == [
        ("POST", address, status) for address, status in zip(addresses, [200, 200, 404], strict=True)
    ]
    assert secret[-9:] not in production.recorder.text()


def _answered(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200)


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"no connection to {request.url}", request=request)


def _too_slow(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout(f"no answer from {request.url}", request=request)


def _redirected(request: httpx.Request) -> httpx.Response:
    return httpx.Response(302, headers={"Location": f"{request.url}/moved"})


@pytest.mark.parametrize("answer", [_answered, _unreachable, _too_slow, _redirected])
@pytest.mark.parametrize(
    ("authority", "origin"),
    [
        ("hooks.invalid", "https://hooks.invalid"),
        ("hooks.invalid:8443", "https://hooks.invalid:8443"),
        ("[2001:db8::1]:8443", "https://[2001:db8::1]:8443"),
        ("user:webhooksecret@hooks.invalid", "https://hooks.invalid"),
    ],
)
@pytest.mark.parametrize("rest", ["/webhooksecret", "", "?webhooksecret"])
def test_a_webhook_address_is_in_no_part_of_what_is_sent(production, answer, authority, origin, rest):
    """However the request ends, with its error logged, raised as another one's cause, and captured."""
    _forget_breadcrumbs()
    production.recorder.envelopes.clear()

    with sentry_sdk.start_transaction(op="task", name="alerts"):
        try:
            with httpx.Client(transport=httpx.MockTransport(answer), follow_redirects=True, max_redirects=2) as client:
                client.post(f"https://{authority}{rest}")
        except httpx.HTTPError as error:
            logging.getLogger("alerts").error("not sent: %r", error, extra={"why": str(error)})
            try:
                raise RuntimeError(f"alert not sent: {error}") from error
            except RuntimeError as ours:
                production.sentry.capture_exception(ours, why=str(error))
        production.sentry.capture_message("done", level="error")
    sentry_sdk.flush()

    [transaction] = production.recorder.transactions()
    [span] = [span for span in transaction["spans"] if span.get("op") == "http.client"]
    assert (span["description"], span["data"]["url"]) == (f"POST {origin}", origin)
    errors = production.recorder.errors()
    assert len(errors) == (1 if answer is _answered else 3)
    for event in errors:
        [crumb] = [crumb for crumb in event["breadcrumbs"]["values"] if crumb.get("type") == "http"]
        assert crumb["data"]["url"] == origin
    recorded = production.recorder.text()
    assert "webhooksecret" not in recorded
    assert "user:" not in recorded


@pytest.mark.parametrize("url", ["https://ntfy.invalid/s3cret", "https://hooks.invalid/services/long-enough/s3cret"])
async def test_the_log_line_of_a_failed_webhook_tells_no_secret(production, url):
    """The line's extra data had an address of up to 30 characters whole, and the end of a longer one."""
    _forget_breadcrumbs()
    production.recorder.envelopes.clear()
    webhooks = importlib.import_module("services.notification.webhook_service")

    async def fetch(*args, **kwargs):
        raise webhooks.safe_fetch.FetchFailedError("the request to the remote host failed")

    with patch.object(webhooks.safe_fetch, "fetch", fetch):
        service = webhooks.WebhookService()
        service.max_retries = 0
        await service.send_alert(webhook_url=url, alert_title="t", alert_message="m")
    sentry_sdk.flush()

    [event] = production.recorder.errors()
    assert event["extra"]["webhook_url"] == url[: url.index("/", 8)]
    assert "s3cret" not in production.recorder.text()


# ---------------------------------------------------------------------------
# core.sentry.capture_exception and capture_message
# ---------------------------------------------------------------------------


def test_capture_exception_and_capture_message_attach_their_context_to_that_event_only(production):
    _forget_breadcrumbs()
    production.recorder.envelopes.clear()

    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)  # sentry_sdk.push_scope() warns that it is deprecated
        production.sentry.capture_exception(RuntimeError("the first"), path="/somewhere", attempt=2)
        production.sentry.capture_message("the second", level="warning", job="nightly")
        sentry_sdk.capture_message("the third")
    sentry_sdk.flush()

    first, second, third = production.recorder.errors()
    assert _raised([first]) == {"RuntimeError"}
    assert (first["extra"]["path"], first["extra"]["attempt"]) == ("/somewhere", 2)
    assert (second["message"], second["level"], second["extra"]["job"]) == ("the second", "warning", "nightly")
    assert "path" not in second["extra"]
    assert third["message"] == "the third"
    assert not {"path", "attempt", "job"} & set(third.get("extra") or {})
