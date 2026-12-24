"""
What core/exception_handlers.py tells of an exception that no route answers, and of a database
error (BUG-711; round 3d, step misc, 2026-12-23).

Both handlers logged str(exc), the first one with the formatted traceback, whose last line is
that text again; Sentry takes an error line as an event, and in production the first 200
characters went into a Slack alert. The texts now follow the rule of core/sentry.py
(tests/test_r3b_misc_sentry_exception_texts.py): type and text for Python's own exceptions and
this application's, the type alone for a library's. The traceback keeps every frame, those of
the chained exceptions included. The answers to the client are what they were.

A small application has main.py's handlers and its request logging, with the real
core/logging.py, core/sentry.py (on a transport that only records), core/alerting.py (Slack is
an httpx.MockTransport), core/middleware.py and core/exception_handlers.py, each loaded from
its file on conftest's mocked settings. Nothing leaves the process.
"""

import json
import logging
import sys
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from tests.test_r3_mail_a_alerting_logs import Provider
from tests.test_r3b_misc_alerting import _Httpx
from tests.test_r3b_misc_sentry_exception_texts import (  # noqa: F401  fixtures and helpers
    CORE,
    SECRET,
    SECRETS,
    UNAVAILABLE,
    StoreError,
    assert_no_secret,
    core_modules,
    input_that_does_not_fit,
    load,
    refused_search,
    second_account_with_the_address,
    sentry,
    told,
)

# The first test imports the libraries that the SDK's integrations hook.
pytestmark = pytest.mark.timeout(300)

REQUEST_ID = "request-4711"


class Lines(logging.Handler):
    """The structured lines of the application's log, as the loggers hand them over."""

    def __init__(self):
        super().__init__()
        self.lines: list[dict] = []

    def emit(self, record) -> None:
        if isinstance(record.msg, dict):
            self.lines.append(record.msg)

    def of(self, event: str) -> dict:
        [line] = [line for line in self.lines if line["event"] == event]
        return line


@pytest.fixture
def api(sentry, monkeypatch):  # noqa: F811  the fixture imported above
    """main.py's exception handlers and request logging, in production, around one route."""
    settings = sentry.settings
    settings.ENVIRONMENT, settings.SLACK_WEBHOOK_URL = "production", "https://hooks.slack.test/services/T0/B0/x"
    settings.SENDGRID_API_KEY = settings.SENDGRID_FROM_EMAIL = settings.ALERT_EMAIL = None

    alerting, slack = load("r3b_misc_handlers_alerting", CORE / "alerting.py"), Provider()
    slack.answer = lambda request: httpx.Response(200, text="ok")
    alerting.httpx = _Httpx(httpx.MockTransport(slack))
    monkeypatch.setitem(sys.modules, "core.alerting", alerting)
    handlers = load("r3b_misc_handlers", CORE / "exception_handlers.py")
    middleware = load("r3b_misc_handlers_middleware", CORE / "middleware.py")

    lines = Lines()
    logging.getLogger().addHandler(lines)  # the sentry fixture puts the root logger's handlers back

    def ask(route):
        app = FastAPI()
        app.add_exception_handler(HTTPException, handlers.http_exception_handler)
        app.add_exception_handler(SQLAlchemyError, handlers.database_exception_handler)
        app.add_exception_handler(Exception, handlers.unhandled_exception_handler)
        app.add_middleware(middleware.RequestLoggingMiddleware)
        app.get("/api/v1/products")(route)
        client = TestClient(app, raise_server_exceptions=False)
        return client.get("/api/v1/products", headers={"X-Correlation-ID": REQUEST_ID})

    def alerts() -> list[dict]:
        return [attachment for request in slack.requests for attachment in json.loads(request.content)["attachments"]]

    return SimpleNamespace(ask=ask, lines=lines, alerts=alerts, sentry=sentry.recorder, settings=settings)


def assert_no_secret_in(*texts) -> None:
    for text in texts:
        for secret in SECRETS:
            assert secret not in str(text), f"{secret!r} told"


# ---------------------------------------------------------------------------
# A library's exception: the type alone
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fails", "type_name"), [(refused_search, "HTTPStatusError"), (input_that_does_not_fit, "ValidationError")]
)
def test_a_librarys_error_that_no_route_answers_is_told_by_its_type(api, fails, type_name):
    def list_products():
        fails()

    response = api.ask(list_products)

    assert response.status_code == 500
    assert response.json() == {"error": "Internal server error", "correlation_id": REQUEST_ID}
    line = api.lines.of("Unhandled exception")
    assert (line["error"], line["error_type"]) == (type_name, type_name)
    assert (line["path"], line["method"]) == ("/api/v1/products", "GET")
    assert ", in list_products\n" in line["traceback"] and f", in {fails.__name__}\n" in line["traceback"]
    assert line["traceback"].splitlines()[-1].split(".")[-1] == type_name
    [alert] = api.alerts()
    assert alert["title"].endswith(f"Unhandled Exception: {type_name}")
    assert alert["text"] == f"Error: {type_name}"
    assert {field["title"]: field["value"] for field in alert["fields"]} == {
        "Path": "/api/v1/products",
        "Method": "GET",
        "Correlation ID": REQUEST_ID,
    }
    assert_no_secret_in(line, alert)
    assert [told(event)[-1] for event in api.sentry.errors() if "exception" in event] == [(type_name, "")]
    assert_no_secret(api.sentry)


def test_a_database_error_is_told_by_its_type(api):
    def list_products():
        second_account_with_the_address()

    response = api.ask(list_products)

    assert response.status_code == 503
    assert response.json() == {
        "error": "A database error occurred. Please try again later.",
        "correlation_id": REQUEST_ID,
    }
    line = api.lines.of("Database error")
    assert (line["error"], line["path"]) == ("IntegrityError", "/api/v1/products")
    [alert] = api.alerts()
    assert alert["title"].endswith("Database Error")
    assert alert["text"] == "Database operation failed: IntegrityError"
    assert_no_secret_in(line, alert)
    [event] = [event for event in api.sentry.errors() if "exception" in event]
    assert told(event)[-1] == ("IntegrityError", "")
    assert_no_secret(api.sentry)


def test_our_own_error_that_repeats_a_librarys_text_loses_that_part(api):
    def list_products():
        try:
            refused_search()
        except httpx.HTTPStatusError as error:
            raise StoreError(f"The search failed: {error}") from error

    assert api.ask(list_products).status_code == 500

    line = api.lines.of("Unhandled exception")
    assert (line["error"], line["error_type"]) == ("StoreError: The search failed: [removed]", "StoreError")
    first, second = line["traceback"].split(
        "\nThe above exception was the direct cause of the following exception:\n\n"
    )
    assert first.splitlines()[-1] == "httpx.HTTPStatusError"
    assert ", in refused_search\n" in first
    assert second.splitlines()[-1] == "services.integration.exceptions.StoreError: The search failed: [removed]"
    [alert] = api.alerts()
    assert alert["text"] == "Error: StoreError: The search failed: [removed]"
    assert_no_secret_in(line, alert)
    assert_no_secret(api.sentry)


def test_sentry_gets_the_whole_line_though_a_librarys_source_begins_as_its_text_does(api, tmp_path):
    """The traceback in the line shows `raise Lost(f"The connection was lost while reading: ...")`, the
    beginning of the withheld text: in Sentry the line ended there, without our own frames and its
    name (found 2026-12-24)."""
    (tmp_path / "some_library.py").write_text(
        "class Lost(Exception):\n    pass\n\n\ndef read(answer):\n"
        '    raise Lost(f"The connection was lost while reading: {answer}")\n'
    )
    library = load("some_library", tmp_path / "some_library.py")

    def list_products():
        try:
            library.read(SECRET)
        except library.Lost as error:
            raise StoreError("The products could not be read") from error

    assert api.ask(list_products).status_code == 500

    traceback = api.lines.of("Unhandled exception")["traceback"]
    assert 'raise Lost(f"The connection was lost while reading: {answer}")\n' in traceback
    [sent] = [
        message
        for event in api.sentry.errors()
        if "exception" not in event and "'traceback'" in (message := event["logentry"]["message"])
    ]
    assert "'event': 'Unhandled exception'" in sent
    assert sent.count('File "') == traceback.count('File "') >= 4
    assert 'raise Lost(f"[removed]' in sent
    assert 'raise StoreError("The products could not be read") from error' in sent
    assert_no_secret(api.sentry)


# ---------------------------------------------------------------------------
# Python's own exceptions and the application's: type and text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "described"),
    [
        (ValueError("plain"), "ValueError: plain"),
        (KeyError("name"), "KeyError: 'name'"),
        (TimeoutError(), "TimeoutError"),
        (StoreError("Your store returned an error."), "StoreError: Your store returned an error."),
    ],
    ids=lambda value: type(value).__name__,
)
def test_the_other_errors_keep_their_texts(api, error, described):
    def list_products():
        raise error

    assert api.ask(list_products).status_code == 500

    line = api.lines.of("Unhandled exception")
    assert (line["error"], line["error_type"]) == (described, type(error).__name__)
    assert line["traceback"].startswith("Traceback (most recent call last):\n")
    assert ", in list_products\n" in line["traceback"]
    assert line["traceback"].endswith(f"{described}\n")
    [alert] = api.alerts()
    assert alert["text"] == f"Error: {described}"
    [event] = [event for event in api.sentry.errors() if "exception" in event]
    assert told(event) == [(type(error).__name__, str(error))]


def test_a_long_text_is_cut_in_the_alert_and_whole_in_the_log(api):
    def list_products():
        raise ValueError("x" * 1000)

    api.ask(list_products)

    [alert] = api.alerts()
    assert alert["text"] == "Error: " + f"ValueError: {'x' * 1000}"[:200]
    assert api.lines.of("Unhandled exception")["error"] == f"ValueError: {'x' * 1000}"


def test_outside_production_no_alert_is_sent(api):
    api.settings.ENVIRONMENT = "staging"

    def list_products():
        second_account_with_the_address()

    assert api.ask(list_products).status_code == 503

    assert api.alerts() == []
    assert api.lines.of("Database error")["error"] == "IntegrityError"


def test_a_5xx_that_a_route_chose_is_logged_with_its_detail_as_before(api):
    def list_products():
        try:
            raise ValueError(SECRET)
        except ValueError as error:
            raise HTTPException(status_code=503, detail=UNAVAILABLE) from error

    response = api.ask(list_products)

    assert (response.status_code, response.json()["detail"]) == (503, UNAVAILABLE)
    assert api.lines.of("HTTP error")["detail"] == UNAVAILABLE
    assert api.alerts() == []
    assert UNAVAILABLE in api.sentry.text()  # what Sentry is told of it
    assert_no_secret(api.sentry)
