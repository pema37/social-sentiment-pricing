"""
POST /api/v1/auth/forgot-password sends no error event to Sentry while no reset e-mail can be sent.

While SendGrid or FRONTEND_URL is not configured, the route answers 503 for every address
(BUG-352). It raised that 503 as an HTTPException, and in production every request then
sent two error events to Sentry: the SDK's FastAPI integration reports every raised 5xx,
and main.py's HTTPException handler logs every 5xx at ERROR, which the SDK's logging
integration reports as well. Both events carried the request body, so every use of the
form sent the address the visitor typed to Sentry. Now the route answers the 503 without
raising it, and logs a warning that names no address (to Sentry, only a breadcrumb).

Not covered here: a sampled transaction carries the request body too, on every route
(core/sentry.py, open in BUGS.md); the tracing rate is 0 in these tests.

The application is main.py's, built from the real modules, with Sentry started by
core.sentry.configure_sentry() the way main.py starts it: at import, before the routers
are added, so that the SDK's integrations wrap every route. The transport only records:
nothing is sent. Run with test values in the environment and without backend/.env, as CI
does.
"""

import contextlib
import importlib
import importlib.util
import logging
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import sentry_sdk
import structlog
from fastapi.testclient import TestClient
from sentry_sdk.transport import Transport

# The first test pays for importing the whole application.
pytestmark = pytest.mark.timeout(300)

URL = "/api/v1/auth/forgot-password"
ADDRESS = "visitor.typed.this@example.com"
UNAVAILABLE = "Password reset by e-mail is not available right now. Please contact support."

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
        settings.SENTRY_TRACES_SAMPLE_RATE = 0.0  # error events only (see the module docstring)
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


@pytest.fixture
def ask(production):
    """POST /forgot-password with `session` in place of the database; Sentry's record starts empty."""
    production.app.state.limiter.reset()  # every test starts with the full budget of every limit
    callers = iter(range(1, 200))

    def ask(session, address: str = ADDRESS):
        production.app.dependency_overrides[production.get_session] = lambda: session
        production.recorder.envelopes.clear()
        client = TestClient(production.app, raise_server_exceptions=False)
        # a caller of its own each time: the limit is 3 requests a minute per caller
        response = client.post(URL, json={"email": address}, headers={"X-Forwarded-For": f"203.0.113.{next(callers)}"})
        sentry_sdk.flush()
        return response

    yield ask
    production.app.dependency_overrides.clear()
    production.app.state.limiter.reset()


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
    assert ADDRESS not in production.recorder.text()
    # Whoever runs the service can still tell why: one warning, which names no address.
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == "api.v1.routes.auth" and record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1 and "not configured" in warnings[0], warnings
    stdout, stderr = capfd.readouterr()
    for where, text in {"log": caplog.text, "stdout": stdout, "stderr": stderr}.items():
        assert ADDRESS not in text, f"the address is in the {where}"


def test_the_recorder_does_see_what_goes_wrong_in_the_route(production, ask, monkeypatch):
    """The check above is about something: an error in the same route does reach the recorder."""
    monkeypatch.setattr(production.settings, "SENDGRID_API_KEY", "SG.test-key-never-real")
    monkeypatch.setattr(production.settings, "SENDGRID_FROM_EMAIL", "no-reply@actualprice.test")
    monkeypatch.setattr(production.settings, "FRONTEND_URL", "https://app.actualprice.test")

    response = ask(_DatabaseGone())

    assert response.status_code == 500
    raised = {
        value.get("type")
        for event in production.recorder.errors()
        for value in (event.get("exception") or {}).get("values", [])
    }
    assert "RuntimeError" in raised
