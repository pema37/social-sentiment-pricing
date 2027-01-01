"""
What an exception says stays out of Sentry when a library wrote it (BUG-711; round 3d, step
misc, 2026-12-23).

The application logs an exception's type and answers with fixed texts, but every event of an
exception carried its text, and a library writes what it was given into its texts: SQLAlchemy
a statement's parameters (addresses, password hashes), httpx a URL with its query string (the
search providers take their API key there), pydantic the input. Three ways in, closed in
core/sentry.py _before_send:

  (a) a 5xx HTTPException raised in an except block is sent with the exceptions it came from:
      the detail the route chose stays, the other texts are blanked;
  (b) the SDK's own Gemini and OpenAI integrations send every failed model call as an event
      with the provider's text: these are dropped, services/ai_generator.py logs the failure's
      type itself;
  (c) an unhandled error, or an error line with its exception: the text of a library's
      exception is blanked, and replaced by [removed] where one of ours or the log line
      repeats it. Python's own exceptions and this application's keep their texts.

Types, modules, mechanisms and frames always stay: the events still group, and still say where
it went wrong. describe_exception() and describe_traceback() tell the same of an exception for
the log lines and alerts of core/exception_handlers.py (tests/test_r3b_misc_exception_handlers.py).

The SDK is the real one, started by configure_sentry() on a transport that only records.
core/logging.py and core/sentry.py are loaded from their files on conftest's mocked settings,
as tests/test_r3b_sentry_scrubbing.py loads them. The errors are real ones: SQLite in memory,
httpx, pydantic, and the Google and OpenAI libraries against a server on this machine.
"""

import copy
import importlib.util
import json
import logging
import sys
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import sentry_sdk
import structlog
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sentry_sdk.transport import Transport
from sqlalchemy import create_engine, text
from starlette.exceptions import HTTPException as StarletteHTTPException

from services.ai_generator import AIGeneratorService, AINoAnswerError, AISpendLimitError, GeminiStreamError

# The first test imports the libraries that the SDK's integrations hook.
pytestmark = pytest.mark.timeout(300)

CORE = Path(__file__).resolve().parents[1] / "core"
FAKE_DSN = "https://public-key@sentry.invalid/1"  # names no reachable host; nothing is sent anyway

ADDRESS = "visitor.typed.this@example.com"
PASSWORD_HASH = "$2b$12$hashhashhashhashhashha"
API_KEY = "serpapi-key-0123456789abcdef"
SECRET = "SECRET text of the cause"
PROVIDER_TEXT = "SECRET provider text: quota of project ssp-prod-4417 exceeded"
SECRETS = (ADDRESS, PASSWORD_HASH, API_KEY, SECRET, PROVIDER_TEXT)
UNAVAILABLE = "The service is not available right now."


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Recorder(Transport):
    """A Sentry transport that keeps every envelope the SDK would send, and sends nothing."""

    def __init__(self):
        super().__init__({"dsn": FAKE_DSN})
        self.envelopes = []

    def capture_envelope(self, envelope) -> None:
        self.envelopes.append(envelope)

    def errors(self) -> list[dict]:
        """The error events (not transactions or sessions) among the envelopes."""
        return [event for envelope in self.envelopes if (event := envelope.get_event()) is not None]

    def text(self) -> str:
        """Everything recorded, as it would have been sent."""
        return "\n".join(envelope.serialize().decode("utf-8", "replace") for envelope in self.envelopes)


@pytest.fixture
def core_modules(mock_core_config, monkeypatch):
    """core/logging.py and core/sentry.py on the mocked settings; the SDK is not started."""
    settings = mock_core_config.settings
    settings.LOG_LEVEL, settings.LOG_FORMAT = "INFO", "json"
    settings.APP_NAME, settings.APP_VERSION, settings.ENVIRONMENT = "actualprice", "1.2.3", "staging"
    settings.SENTRY_DSN = FAKE_DSN
    settings.SENTRY_TRACES_SAMPLE_RATE, settings.SENTRY_PROFILES_SAMPLE_RATE = 1.0, 0.0
    core_logging = load("r3b_misc_core_logging", CORE / "logging.py")
    monkeypatch.setitem(sys.modules, "core.logging", core_logging)
    core_sentry = load("r3b_misc_core_sentry", CORE / "sentry.py")
    monkeypatch.setitem(sys.modules, "core.sentry", core_sentry)
    return SimpleNamespace(logging=core_logging, sentry=core_sentry, settings=settings)


@pytest.fixture
def sentry(core_modules, monkeypatch):
    """The application's logging and Sentry, as main.py starts them, on a recording transport."""
    recorder, real_init = Recorder(), sentry_sdk.init
    monkeypatch.setattr(sentry_sdk, "init", lambda **options: real_init(**options, transport=recorder))
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    structlog_config = structlog.get_config() if structlog.is_configured() else None
    try:
        core_modules.logging.configure_logging()
        core_modules.sentry.configure_sentry()
        assert sentry_sdk.get_client().transport is recorder, "configure_sentry() did not start the SDK"
        yield SimpleNamespace(
            module=core_modules.sentry,
            settings=core_modules.settings,
            recorder=recorder,
            structured_logger=core_modules.logging.get_logger("services.accounts"),
            standard_logger=logging.getLogger("services.accounts"),
        )
    finally:
        sentry_sdk.get_client().close()
        sentry_sdk.get_global_scope().set_client(None)
        root.handlers[:] = handlers
        root.setLevel(level)
        if structlog_config is None:
            structlog.reset_defaults()
        else:
            structlog.configure(**structlog_config)


# ---------------------------------------------------------------------------
# Real errors of libraries, with something in their texts that is nobody's business
# ---------------------------------------------------------------------------


def second_account_with_the_address():
    """SQLite refuses the second row; SQLAlchemy's IntegrityError prints its parameters."""
    insert = text("INSERT INTO users (email, password_hash) VALUES (:email, :password_hash)")
    account = {"email": ADDRESS, "password_hash": PASSWORD_HASH}
    engine = create_engine("sqlite://")
    with engine.connect() as connection:
        connection.execute(text("CREATE TABLE users (email TEXT UNIQUE, password_hash TEXT)"))
        connection.execute(insert, account)
        connection.execute(insert, account)


def refused_search():
    """The URL of the request is in the error's text, with the key among its parameters (and a
    token, which core/logging.py redacts in a line before Sentry reads the line)."""
    parameters = {"q": "men's shoes", "access_token": "shop-token-1", "api_key": API_KEY}
    request = httpx.Request("GET", "https://serpapi.invalid/search.json", params=parameters)
    httpx.Response(403, request=request).raise_for_status()


class Login(BaseModel):
    email: int


def input_that_does_not_fit():
    """pydantic quotes the input."""
    Login(email=ADDRESS)


LIBRARY_ERRORS = [
    pytest.param(second_account_with_the_address, "IntegrityError", id="SQLAlchemy"),
    pytest.param(refused_search, "HTTPStatusError", id="httpx"),
    pytest.param(input_that_does_not_fit, "ValidationError", id="pydantic"),
]


class StoreError(Exception):
    """An exception of the application's own."""


StoreError.__module__ = "services.integration.exceptions"


def assert_no_secret(recorder: Recorder) -> None:
    recorded = recorder.text()
    for secret in SECRETS:
        assert secret not in recorded, f"{secret!r} would have been sent"


def told(event: dict) -> list[tuple[str, str]]:
    """(type, text) of each exception of an event, the outermost last."""
    return [(exception["type"], exception["value"]) for exception in event["exception"]["values"]]


def functions(event: dict) -> set[str]:
    """The functions named in the frames of an event's exceptions."""
    return {
        frame["function"] for exception in event["exception"]["values"] for frame in exception["stacktrace"]["frames"]
    }


def ask(route, status: int) -> None:
    """One request to an application (made here: the SDK is started) whose only route is `route`."""
    app = FastAPI()
    app.get("/")(route)
    assert TestClient(app, raise_server_exceptions=False).get("/").status_code == status


# ---------------------------------------------------------------------------
# (a) A 5xx HTTPException and what it came from
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("http_exception", [HTTPException, StarletteHTTPException], ids=["FastAPI's", "Starlette's"])
@pytest.mark.parametrize("chained", ["from the error", "in the except block"])
def test_a_503_carries_its_detail_and_nothing_of_its_cause(sentry, http_exception, chained):
    def look_up():
        raise ValueError(SECRET)

    def route():
        try:
            look_up()
        except ValueError as error:
            if chained == "from the error":
                raise http_exception(status_code=503, detail=UNAVAILABLE) from error
            raise http_exception(status_code=503, detail=UNAVAILABLE)  # as about 30 routes do

    ask(route, status=503)

    [event] = sentry.recorder.errors()
    assert told(event) == [("ValueError", ""), ("HTTPException", UNAVAILABLE)]
    assert {"look_up", "route"} <= functions(event)
    assert all(exception["mechanism"]["type"] for exception in event["exception"]["values"])
    assert_no_secret(sentry.recorder)


def test_a_503s_detail_that_repeats_a_librarys_text_loses_that_part(sentry):
    def route():
        try:
            refused_search()
        except httpx.HTTPStatusError as error:
            raise HTTPException(status_code=503, detail={"message": f"Failed: {error}", "code": 7}) from error

    ask(route, status=503)

    [event] = sentry.recorder.errors()
    assert [type_name for type_name, _ in told(event)] == ["HTTPStatusError", "HTTPException"]
    assert [value.replace('"', "'") for _, value in told(event)] == ["", "{'message': 'Failed: [removed]', 'code': 7}"]
    assert_no_secret(sentry.recorder)


def test_a_503s_detail_may_say_what_our_own_error_behind_it_says(sentry):
    """The route chose to tell it; without it the event would not say what happened."""
    detail = "Your store did not answer in time. Please try again."

    def route():
        try:
            raise StoreError("Your store did not answer in time (attempt 3)")
        except StoreError as error:
            raise HTTPException(status_code=503, detail=detail) from error

    ask(route, status=503)

    [event] = sentry.recorder.errors()
    assert told(event) == [("StoreError", ""), ("HTTPException", detail)]


def test_an_error_line_about_a_503_keeps_the_detail_only(sentry):
    try:
        try:
            raise ValueError(SECRET)
        except ValueError as error:
            raise HTTPException(status_code=503, detail=UNAVAILABLE) from error
    except HTTPException as error:
        sentry.standard_logger.exception("Approval failed for %s: %s", "4711", error.__cause__)

    [event] = sentry.recorder.errors()
    assert told(event) == [("ValueError", ""), ("HTTPException", UNAVAILABLE)]
    assert event["logentry"]["formatted"] == "Approval failed for 4711: [removed]"
    assert_no_secret(sentry.recorder)


# ---------------------------------------------------------------------------
# (b) The SDK's own events of failed model calls
# ---------------------------------------------------------------------------


@pytest.fixture
def providers(monkeypatch):
    """A server on this machine stands in for Google and OpenAI and refuses every request, with
    a text of its own. Yields the paths it was asked for."""
    paths: list[str] = []

    class Refuses(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            paths.append(self.path)
            error = {"code": 400, "message": PROVIDER_TEXT, "status": "INVALID_ARGUMENT", "type": "invalid"}
            body = json.dumps({"error": error}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            """Not on stderr."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Refuses)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    yield paths
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def generator(providers, monkeypatch):
    """The app's AI service as it builds itself, with a key for each provider, and its own log lines."""
    from openai import AsyncOpenAI

    module = sys.modules[AIGeneratorService.__module__]
    for name in ("GEMINI_AVAILABLE", "GEMINI_NEW_API", "OPENAI_AVAILABLE"):
        monkeypatch.setattr(module, name, True)
    monkeypatch.setattr(module, "AsyncOpenAI", AsyncOpenAI, raising=False)
    monkeypatch.setattr(module, "settings", SimpleNamespace(GEMINI_API_KEY="gemini-key", OPENAI_API_KEY="openai-key"))
    monkeypatch.setattr(module, "logger", logging.getLogger("services.ai_generator"))
    return AIGeneratorService()


async def test_a_failed_model_call_sends_no_event_of_the_sdks_own(sentry, generator, providers):
    """Gemini fails and then OpenAI: one event, the line services/ai_generator.py logs for it."""
    with pytest.raises(ValueError, match="All AI services failed"):
        await generator.generate_text("System prompt", "User message")

    assert [path.split("?")[0].rsplit("/", 1)[-1] for path in providers] == [
        "gemini-3.6-flash:generateContent",
        "completions",
    ]
    [event] = sentry.recorder.errors()
    assert event["logger"] == "services.ai_generator"
    assert event["logentry"]["formatted"].startswith("OpenAI also failed: BadRequestError")
    assert "exception" not in event
    assert_no_secret(sentry.recorder)


GEMINI_ONLY = {
    "with a config": lambda generator: generator.generate_content_with_config("Prompt", purpose="test"),
    "a stream": lambda generator: _all(generator.stream_content("Prompt")),
    "a stream with a config": lambda generator: _all(generator.stream_content_with_config("Prompt", purpose="test")),
}


async def _all(stream) -> list:
    return [part async for part in stream]


@pytest.mark.parametrize("call", GEMINI_ONLY.values(), ids=GEMINI_ONLY.keys())
async def test_every_kind_of_gemini_call_is_reported_by_our_own_lines_only(sentry, generator, call):
    with pytest.raises(Exception) as raised:  # the library's error, or ours for a stream
        await call(generator)

    assert type(raised.value).__name__ in ("ClientError", "GeminiStreamError")
    assert {event.get("logger") for event in sentry.recorder.errors()} <= {"services.ai_generator"}
    assert_no_secret(sentry.recorder)


async def test_a_model_error_that_nobody_handles_is_still_reported(sentry, generator):
    """Dropping the integration's event does not take the later one for the same exception with it."""
    try:
        await generator.generate_openai_chat([{"role": "user", "content": "Hello"}], purpose="test")
    except Exception as error:
        sentry.module.capture_exception(error, path="/api/v1/support/chat")

    [event] = sentry.recorder.errors()
    assert told(event)[-1] == ("BadRequestError", "")
    assert event["extra"]["path"] == "/api/v1/support/chat"
    assert_no_secret(sentry.recorder)


# ---------------------------------------------------------------------------
# (c) A library's exception: its type and frames, not its text
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("fails", "type_name"), LIBRARY_ERRORS)
def test_a_librarys_error_that_no_route_answers_loses_its_text(sentry, fails, type_name):
    def route():
        fails()

    ask(route, status=500)

    events = sentry.recorder.errors()
    assert [told(event)[-1] for event in events] == [(type_name, "")] * len(events) != []
    assert {"route", fails.__name__} <= functions(events[0])
    assert_no_secret(sentry.recorder)


@pytest.mark.parametrize(("fails", "type_name"), LIBRARY_ERRORS)
def test_an_error_line_with_a_librarys_error_loses_its_text(sentry, fails, type_name):
    log = sentry.standard_logger
    for write in (  # each about an error of its own: the SDK sends one event for an exception
        lambda error: log.exception("The account was not saved"),
        lambda error: log.error(f"The account was not saved: {error}", exc_info=True),
        lambda error: log.error("The account was not saved: %s (%r)", error, error, exc_info=True),
    ):
        try:
            fails()
        except Exception as error:
            write(error)

    template, formatted, with_arguments = sentry.recorder.errors()
    assert [told(event)[-1] for event in (template, formatted, with_arguments)] == [(type_name, "")] * 3
    assert fails.__name__ in functions(template)
    assert template["logentry"]["message"] == "The account was not saved"
    assert formatted["logentry"]["message"] == "The account was not saved: [removed]"
    assert formatted["logentry"]["formatted"] == "The account was not saved: [removed]"
    line = with_arguments["logentry"]
    assert line["formatted"].startswith("The account was not saved: [removed] (")
    assert line["formatted"].endswith("[removed])")
    # core/logging.py writes a line with a token in it out, and redacts it, before Sentry reads it
    assert line["message"] in ("The account was not saved: %s (%r)", line["formatted"])
    assert_no_secret(sentry.recorder)


@pytest.mark.parametrize(("fails", "type_name"), LIBRARY_ERRORS)
@pytest.mark.parametrize("chained", ["from the error", "in the except block", "from None"])
@pytest.mark.parametrize("kind", [ValueError, StoreError])
def test_an_error_that_repeats_a_librarys_text_loses_that_part(sentry, fails, type_name, chained, kind):
    try:
        try:
            fails()
        except Exception as error:
            if chained == "from the error":
                raise kind(f"The account was not saved: {error}") from error
            if chained == "from None":
                raise kind(f"The account was not saved: {error}") from None
            raise kind(f"The account was not saved: {error}")
    except kind as error:
        ours = error
    sentry.module.capture_exception(ours)  # when nothing is being handled any more

    [event] = sentry.recorder.errors()
    assert told(event)[-1] == (kind.__name__, "The account was not saved: [removed]")
    assert ((type_name, "") in told(event)) is (chained != "from None")
    assert_no_secret(sentry.recorder)


@pytest.mark.parametrize(("fails", "type_name"), LIBRARY_ERRORS)
def test_a_structured_line_about_a_librarys_error_loses_its_text(sentry, fails, type_name):
    """core/middleware.py's "Request failed" was one with the text until 2026-12-24."""
    try:
        fails()
    except Exception as error:
        sentry.structured_logger.error("Request failed", error=str(error), error_type=type(error).__name__)
        sentry.structured_logger.exception(f"The account was not saved: {error}")
    try:
        fails()  # another: the SDK sends one event for an exception
    except Exception as error:
        kept = error
    sentry.structured_logger.error("The account was not saved", exc_info=kept)  # after the except block

    fields, formatted, after = sentry.recorder.errors()
    assert fields["logentry"]["message"] == "Request failed" and "exception" not in fields
    assert {**fields["extra"]["fields"], "correlation_id": ""} == {
        "error": "[removed]",
        "error_type": type_name,
        "correlation_id": "",
    }
    assert formatted["logentry"]["message"] == "The account was not saved: [removed]"
    assert after["logentry"]["message"] == "The account was not saved"
    assert [told(event)[-1] for event in (formatted, after)] == [(type_name, "")] * 2
    assert fails.__name__ in functions(formatted) & functions(after)
    assert_no_secret(sentry.recorder)


@pytest.mark.parametrize(("fails", "type_name"), LIBRARY_ERRORS)
@pytest.mark.parametrize("ending", ["", "...", " (attempt 2)"])
def test_a_text_that_was_cut_short_is_known_by_its_beginning(sentry, fails, type_name, ending):
    """Some lines tell the first characters of a text only: workers/tasks/ingestion_tasks.py 500 of
    them, services/audit/store_scanner.py 200."""
    try:
        fails()
    except Exception as error:
        sentry.standard_logger.error(f"Mention 4711 failed: {type_name}: {str(error)[:200]}{ending}")
        sentry.structured_logger.error("Mention failed", mention=4711, error=f"{type_name}: {str(error)[:200]}{ending}")

    standard, structured = sentry.recorder.errors()
    assert standard["logentry"]["formatted"] == f"Mention 4711 failed: {type_name}: [removed]"
    assert structured["logentry"]["message"] == "Mention failed"
    assert structured["extra"]["fields"]["mention"] == 4711
    assert structured["extra"]["fields"]["error"] == f"{type_name}: [removed]"
    assert_no_secret(sentry.recorder)


def test_a_text_that_the_sdk_cuts_short_is_withheld_too(sentry):
    """It keeps 100,000 bytes of a text, before the hook sees the event."""
    try:
        raise httpx.RemoteProtocolError(f"an answer without an end: {ADDRESS} " * 5000)
    except httpx.RemoteProtocolError as error:
        sentry.standard_logger.error(f"The search failed: {error}", exc_info=True)

    [event] = sentry.recorder.errors()
    assert told(event)[-1] == ("RemoteProtocolError", "")
    assert event["logentry"]["formatted"] == "The search failed: [removed]"
    assert_no_secret(sentry.recorder)


def test_errors_a_line_holds_itself_lose_their_texts(sentry):
    """As asyncio.gather(..., return_exceptions=True) hands them over: nothing is being handled."""
    errors = []
    for fails in (second_account_with_the_address, input_that_does_not_fit):
        try:
            fails()
        except Exception as error:
            errors.append(error)

    sentry.standard_logger.error("Two jobs failed: %s", errors)
    sentry.structured_logger.error("Two jobs failed", results={"errors": errors, "done": 1})

    standard, structured = sentry.recorder.errors()
    said = "[IntegrityError[removed], [removed]]"  # pydantic's repr() is its text, without the type
    assert standard["logentry"]["formatted"] == f"Two jobs failed: {said}"
    assert structured["extra"]["fields"]["results"] == {"errors": ["IntegrityError[removed]", "[removed]"], "done": 1}
    assert_no_secret(sentry.recorder)


def test_a_message_and_extra_data_that_repeat_a_librarys_text_lose_that_part(sentry):
    try:
        refused_search()
    except httpx.HTTPStatusError as error:
        sentry.module.capture_message(f"Search refused: {error}", level="error", reason=[str(error)], tries=2)

    [event] = sentry.recorder.errors()
    assert event["message"] == "Search refused: [removed]"
    assert (event["extra"]["reason"], event["extra"]["tries"]) == (["[removed]"], 2)
    assert_no_secret(sentry.recorder)


def test_a_librarys_errors_in_a_group_lose_their_texts_too(sentry):
    errors = []
    for fails in (second_account_with_the_address, refused_search):
        try:
            fails()
        except Exception as error:
            errors.append(error)

    sentry.module.capture_exception(ExceptionGroup("two of three jobs failed", [*errors, StoreError("no store")]))

    [event] = sentry.recorder.errors()
    assert set(told(event)) >= {
        ("ExceptionGroup", "two of three jobs failed"),
        ("IntegrityError", ""),
        ("HTTPStatusError", ""),
        ("StoreError", "no store"),
    }
    assert_no_secret(sentry.recorder)


@pytest.mark.parametrize(
    ("error", "value"),
    [
        (ValueError("plain"), "plain"),
        (KeyError("name"), "'name'"),
        (json.JSONDecodeError("Expecting value", "<html>", 0), "Expecting value: line 1 column 1 (char 0)"),
        (StoreError("Your store returned an error."), "Your store returned an error."),
    ],
    ids=lambda value: type(value).__name__,
)
def test_pythons_errors_and_our_own_keep_their_texts(sentry, error, value):
    def route():
        raise error

    ask(route, status=500)

    events = sentry.recorder.errors()
    assert [told(event) for event in events] == [[(type(error).__name__, value)]] * len(events) != []


def test_an_error_line_without_an_exception_is_as_before(sentry):
    sentry.standard_logger.error("Webhook refused (%s), attempt %d", "HTTP 500", 2)
    sentry.structured_logger.error("HTTP error", status_code=503, detail=UNAVAILABLE)

    standard, structured = sentry.recorder.errors()
    assert standard["logentry"] == {
        "message": "Webhook refused (%s), attempt %d",
        "formatted": "Webhook refused (HTTP 500), attempt 2",
        "params": ["HTTP 500", 2],
    }
    assert structured["logentry"] == {"message": "HTTP error", "formatted": "HTTP error", "params": []}
    assert structured["extra"]["fields"]["status_code"] == 503
    assert structured["extra"]["fields"]["detail"] == UNAVAILABLE
    assert "exception" not in standard and "exception" not in structured


# ---------------------------------------------------------------------------
# A line of core.logging.get_logger() makes the event of a standard logger's (BUG-832)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "formatted"),
    [
        (("Scout phase failed: %s (attempt %d)", "HTTP 500", 2), "Scout phase failed: HTTP 500 (attempt 2)"),
        (("Migration run: %s", {"dead": 1, "migrated": 2}), "Migration run: {'dead': 1, 'migrated': 2}"),
        (("Migration run: %s", {}), "Migration run: {}"),
        (("%(dead)d of %(all)d stores", {"dead": 1, "all": 3}), "1 of 3 stores"),
        (("At 100% now",), "At 100% now"),
        (("%s of %s", "/ws?token=eyJhbGciOiJIUzI1NiJ9"), "%s of %s"),
        (("connected: %s", "/ws?token=eyJhbGciOiJIUzI1NiJ9"), "connected: /ws?token=[REDACTED]"),
        (("connected with token=%s", "eyJhbGciOiJIUzI1NiJ9"), "connected with token=[REDACTED]"),
        (("connected with %s=%s", "token", "eyJhbGciOiJIUzI1NiJ9"), "connected with token=[REDACTED]"),
    ],
    ids=[
        "arguments",
        "one dict",
        "an empty dict",
        "names",
        "none",
        "do not fit",
        "a token",
        "a token after its name",
        "a token and its name",
    ],
)
def test_a_structured_lines_event_has_its_text_and_its_arguments(sentry, line, formatted):
    fit = formatted != "%s of %s"
    for _ in range(2):
        sentry.structured_logger.error(*line, store="4711")
    if fit:  # else the standard library prints an error of its own, and the SDK makes no event
        sentry.standard_logger.error(*line)

    first, second, *standard = sentry.recorder.errors()
    assert first["logentry"]["formatted"] == formatted
    # No time and no correlation id in it: Sentry makes one issue of the two
    assert first["logentry"] == second["logentry"]
    for event in standard:
        assert [event[name] for name in ("logentry", "level", "logger")] == [
            first[name] for name in ("logentry", "level", "logger")
        ]
    assert len(standard) == fit
    fields = dict(first["extra"]["fields"])
    assert fields.pop("correlation_id") and fields.pop("store") == "4711"
    assert fields == ({} if fit else {"positional_args": ["/ws?token=[REDACTED]"]})
    assert "eyJhbGciOiJIUzI1NiJ9" not in sentry.recorder.text()


def test_a_structured_line_that_cannot_be_read_makes_an_event_all_the_same(sentry):
    sentry.structured_logger.error("Two stores failed", positional_args=2)  # a name structlog keeps for itself

    [event] = sentry.recorder.errors()
    assert "Two stores failed" in event["logentry"]["message"]


def test_the_event_of_a_structured_line_has_its_own_copy_of_what_the_line_was_given(sentry):
    """The scrubber writes into the event's data: a route still answers with the dict it has logged."""
    detail = {
        "message": UNAVAILABLE,
        "email": ADDRESS,
        "stores": [{"access_token": API_KEY}],
        "of": ({"email": ADDRESS},),
    }
    before = copy.deepcopy(detail)

    sentry.structured_logger.error("HTTP error", detail=detail)

    assert detail == before
    [event] = sentry.recorder.errors()
    assert event["extra"]["fields"]["detail"]["message"] == UNAVAILABLE
    assert_no_secret(sentry.recorder)

    detail["detail"] = detail  # without an end
    sentry.structured_logger.error("HTTP error", detail=detail)
    assert [event["logentry"]["message"] for event in sentry.recorder.errors()] == ["HTTP error"] * 2


@pytest.mark.parametrize("kind", ["structured", "standard"])
def test_a_token_in_an_exceptions_text_is_redacted_as_it_is_in_the_line(sentry, kind):
    try:
        raise ValueError("cannot open wss://api.invalid/ws?token=eyJhbGciOiJIUzI1NiJ9")
    except ValueError:
        getattr(sentry, f"{kind}_logger").exception("No live prices")

    [event] = sentry.recorder.errors()
    assert told(event) == [("ValueError", "cannot open wss://api.invalid/ws?token=[REDACTED]")]


def test_sentry_does_nothing_with_a_line_below_error(sentry, monkeypatch):
    read, as_a_standard_record = [], sentry.module._as_a_standard_record
    monkeypatch.setattr(
        sentry.module, "_as_a_standard_record", lambda record: read.append(record) or as_a_standard_record(record)
    )

    for logger in (sentry.structured_logger, sentry.standard_logger):
        logger.info("Page 1 of %s", "a.myshopify.com")
        logger.warning("Page 2 was slow")
    sentry.structured_logger.error("Page 3 was empty")

    assert [record.levelname for record in read] == ["ERROR"]
    [event] = sentry.recorder.errors()
    assert "log" not in {crumb.get("type") for crumb in (event.get("breadcrumbs") or {}).get("values", [])}


@pytest.mark.parametrize("kind", ["structured", "standard"])
def test_an_exception_that_a_line_shows_and_the_route_lets_out_is_one_event(sentry, kind):
    """In a thread of its own, as here, the SDK does not know the second one again (BUG-834)."""
    log = getattr(sentry, f"{kind}_logger")

    def route():
        try:
            raise StoreError("no store")
        except StoreError:
            log.exception("The prices were not read")
            raise

    ask(route, status=500)

    [event] = [event for event in sentry.recorder.errors() if event.get("logger") == "services.accounts"]
    assert event["logentry"]["message"] == "The prices were not read"
    assert told(event) == [("StoreError", "no store")]
    assert "route" in functions(event)
    assert len([event for event in sentry.recorder.errors() if "exception" in event]) == 1


def test_an_exception_that_is_kept_and_raised_again_is_one_event_for_each_request(sentry):
    kept = StoreError("no store")

    def route():
        try:
            raise kept
        except StoreError:
            sentry.structured_logger.exception("The prices were not read")
            raise

    ask(route, status=500)
    ask(route, status=500)

    assert [told(event) for event in sentry.recorder.errors()] == [[("StoreError", "no store")]] * 2


# ---------------------------------------------------------------------------
# A day whose total for AI is spent (BUG-709): the owner has been told
# ---------------------------------------------------------------------------


@pytest.fixture
def day(monkeypatch):
    """What core/ai_spend.py says of the day: `day.is_spent`."""
    said = SimpleNamespace(is_spent=True)
    monkeypatch.setitem(sys.modules, "core.ai_spend", SimpleNamespace(ai_day_is_spent=lambda: said.is_spent))
    return said


def refused_in_the_service():
    try:
        raise AISpendLimitError("What the AI providers may cost today is spent")
    except Exception as error:
        logging.getLogger("services.accounts").error("AI generation failed: %s", type(error).__name__)
        raise AINoAnswerError("AI generation failed") from error


def refused_in_a_stream():
    """This error carries no cause and no context, and says itself that no model answered."""
    raise GeminiStreamError(no_answer=True)


@pytest.mark.parametrize("kind", ["structured", "standard"])
@pytest.mark.parametrize("refused", [refused_in_the_service, refused_in_a_stream])
def test_a_request_that_is_refused_then_makes_no_event(sentry, day, refused, kind):
    """Not its lines, with the exception or without, and not the 503. On another day each of them does: an outage."""
    log = getattr(sentry, f"{kind}_logger")

    def route():
        try:
            refused()
        except Exception as error:
            log.error("No description for %s", "4711")
            log.exception("Description generation failed")
            log.error("The cause: %s", error)
            raise HTTPException(status_code=503, detail=UNAVAILABLE) from None

    ask(route, status=503)
    assert sentry.recorder.errors() == []

    day.is_spent = False
    ask(route, status=503)
    assert len(sentry.recorder.errors()) >= 4


def test_every_other_error_is_reported_on_such_a_day(sentry, day):
    """One of a request that has nothing to do with it, and one that came up while the refusal was being handled."""

    def another_page():
        raise StoreError("no store")

    def the_answer_without_a_model():
        try:
            refused_in_a_stream()
        except GeminiStreamError:
            raise StoreError("no list of words")

    for route in (another_page, the_answer_without_a_model):
        ask(route, status=500)

    first, second = sentry.recorder.errors()
    assert told(first) == [("StoreError", "no store")]
    assert told(second)[-1] == ("StoreError", "no list of words")


def test_the_line_that_tells_of_the_day_is_reported(sentry, day):
    logging.getLogger("core.ai_spend").error("The day's total for AI is spent (%s dollars)", 6)

    [event] = sentry.recorder.errors()
    assert event["logentry"]["formatted"] == "The day's total for AI is spent (6 dollars)"


# ---------------------------------------------------------------------------
# _before_send, by itself
# ---------------------------------------------------------------------------


@pytest.fixture
def before_send(core_modules):
    return core_modules.sentry._before_send


@pytest.mark.parametrize("kind", ["structured", "standard"])
@pytest.mark.parametrize(("status", "events"), [(404, 0), (422, 0), (409, 1), (503, 1)])
def test_an_error_line_about_a_404_or_a_422_is_still_dropped(sentry, status, events, kind):
    try:
        raise HTTPException(status_code=status, detail="Product not found")
    except HTTPException:
        getattr(sentry, f"{kind}_logger").exception("The product was not shown")

    assert [told(event) for event in sentry.recorder.errors()] == [[("HTTPException", "Product not found")]] * events


@pytest.mark.parametrize("status", [404, 422])
def test_a_404_and_a_422_are_still_dropped(before_send, status):
    error = HTTPException(status_code=status, detail="Not found")
    event = {"exception": {"values": [{"type": "HTTPException", "module": "fastapi.exceptions", "value": "Not found"}]}}

    assert before_send(event, {"exc_info": (HTTPException, error, None)}) is None
    assert before_send(copy.deepcopy(event), {}) == event  # it is the exception that says so


@pytest.mark.parametrize("mechanism", ["google_genai", "openai"])
def test_an_event_of_the_model_integrations_is_dropped_whichever_exception_names_them(before_send, mechanism):
    named, other = {"type": mechanism, "handled": False}, {"type": "chained", "handled": False}
    values = [{"type": "A", "value": "x", "mechanism": other}, {"type": "B", "value": "y", "mechanism": named}]

    assert before_send({"exception": {"values": values}}, {}) is None
    assert before_send({"exception": {"values": values[::-1]}}, {}) is None
    assert before_send({"exception": values}, {}) is None  # the older form
    assert before_send({"exception": {"values": values[:1]}}, {}) is not None


ODD_EVENTS = [
    [],
    "message",
    {},
    {"message": "something happened", "level": "error"},
    {"exception": None, "logentry": None},
    {"exception": "ValueError", "logentry": "failed"},
    {"exception": {"values": None}, "logentry": {"message": None, "params": None}},
    {"exception": {"values": [None, 7, "text", []]}},
    {"exception": [{"type": "RuntimeError", "value": "went away"}]},
    {"exception": {"values": [{"type": ["odd"], "value": {"no": "text"}, "mechanism": "odd"}]}},
    {"exception": {"values": [{"mechanism": {"type": ["odd"]}}, {"mechanism": {}}]}},
    {"exception": {"values": [{"type": "KeyError", "value": 7, "mechanism": None}]}, "logentry": []},
    {"logentry": {"message": 7, "formatted": ["a", {"b": None}], "params": {"c": ("d", 1.5)}}},
]


@pytest.mark.parametrize("event", ODD_EVENTS, ids=lambda event: json.dumps(event)[:60])
@pytest.mark.parametrize("hint", [{}, None, {"exc_info": None}, {"exc_info": (None, None, None)}, {"log_record": 7}])
def test_an_event_or_a_hint_of_an_odd_shape_passes(before_send, event, hint):
    assert before_send(copy.deepcopy(event), hint) == event

    # also when there is a text to look for
    try:
        refused_search()
    except httpx.HTTPStatusError:
        assert before_send(copy.deepcopy(event), hint) == event


def test_an_event_without_an_end_passes(before_send):
    """The SDK sends none, but a hook that raises loses the event."""
    endless: dict = {"path": "/api/v1/products"}
    endless["again"] = endless
    try:
        refused_search()
    except httpx.HTTPStatusError as error:
        event = before_send({"extra": endless, "logentry": {"message": f"Failed: {error}"}}, {})

    assert event["logentry"] == {"message": "Failed: [removed]"}
    assert event["extra"]["again"]["path"] == "/api/v1/products"


def test_a_librarys_value_that_is_no_text_is_blanked_too(before_send):
    odd = [["a list"], {"a": "dict"}, 7]
    values = [{"type": "Odd", "module": "library.errors", "value": value} for value in odd]
    values.append({"type": "Odd", "module": 7, "value": "a module that is no text"})
    values.append({"type": "Odd", "module": "library.errors", "value": None})
    values.append({"type": "Odd", "module": "library.errors"})

    event = before_send({"exception": {"values": values}}, {})

    assert [exception.get("value", "none") for exception in event["exception"]["values"]] == [
        "",
        "",
        "",
        "",
        None,
        "none",
    ]


@pytest.mark.parametrize(
    ("module", "ours"),
    [
        (None, True),
        ("builtins", True),
        ("json.decoder", True),
        ("sqlite3", True),
        *((package, True) for package in ("api", "core", "db", "main", "models", "schemas", "services", "workers")),
        ("services.payment.mnee_client", True),
        ("sqlalchemy.exc", False),
        ("httpx", False),
        ("pydantic_core._pydantic_core", False),
        ("google.genai.errors", False),
        ("servicesque.errors", False),
        ("library.services", False),
        ("", False),
    ],
)
def test_whose_texts_are_told(before_send, module, ours):
    exception = {"type": "SomeError", "module": module, "value": "some text"}

    event = before_send({"exception": {"values": [exception]}}, {})

    assert event["exception"]["values"] == [{**exception, "value": "some text" if ours else ""}]


def test_texts_with_the_same_beginning_are_all_taken_out(before_send):
    """Two answers of one service differ behind their first words only, where the key is."""
    values = [
        {"type": "HTTPStatusError", "module": "httpx", "value": f"Client error for url 'https://serp.invalid/{path}'"}
        for path in (f"search?key={API_KEY}", "account?key=another-key-4711")
    ]
    line = " / ".join(value["value"] for value in values)

    event = before_send({"exception": {"values": values}, "logentry": {"message": f"Failed: {line}, twice"}}, {})

    assert event["logentry"]["message"] == "Failed: [removed] / [removed], twice"


def test_a_text_cut_short_goes_whole_though_another_is_its_beginning(before_send):
    """Random events showed it (2026-12-24): the shorter text was taken out of the longer one, whose
    beginning was then gone, and the rest of it stayed."""
    shorter = "peer closed connection without sending complete message body"
    longer = f"{shorter} (received 12 bytes, expected 4711) for the request of {ADDRESS} (attempt 2)"
    values = [{"type": "RemoteProtocolError", "module": "httpx", "value": value} for value in (shorter, longer)]
    line = f"Failed twice: {shorter}, then {longer[:-4]}..."

    event = before_send({"exception": {"values": values}, "logentry": {"message": line}}, {})

    assert event["logentry"]["message"] == "Failed twice: [removed], then [removed]"


def test_a_line_goes_on_behind_a_text_that_another_quotes_whole(before_send):
    """SQLAlchemy's repr() has the first line of its text only: quoted whole, that is no text cut short."""
    first_line = "(sqlite3.IntegrityError) UNIQUE constraint failed: users.email"
    values = [
        {"type": "IntegrityError", "module": "sqlalchemy.exc", "value": f"{first_line}\n[parameters: ('{ADDRESS}',)]"},
        {"type": "JobFailed", "module": "library.jobs", "value": f"IntegrityError('{first_line}')"},
    ]
    line = f"Not saved: IntegrityError('{first_line}'), tried twice"

    event = before_send({"exception": {"values": values}, "logentry": {"message": line}}, {})

    assert event["logentry"]["message"] == "Not saved: [removed], tried twice"


@pytest.mark.parametrize("line_break", ["\n", "\\n"], ids=["a line break", "one that repr() wrote"])
def test_a_text_cut_short_takes_the_rest_of_its_line_only(before_send, line_break):
    """The first words of a text are in the source line that raised it, which a traceback shows: the
    lines behind it, our own frames among them, did not reach Sentry (found 2026-12-24)."""
    text = f"The connection was lost while reading: {ADDRESS} asked for 4711 bytes"
    lines = [
        'raise Lost(f"The connection was lost while reading: {answer}")',
        "library.errors.Lost",
        f"Tried again: {text[:70]}... and a third time: {text}",
        "RuntimeError: the cache could not be read",
    ]
    values = [{"type": "Lost", "module": "library.errors", "value": text}]

    event = before_send(
        {"exception": {"values": values}, "logentry": {"message": line_break.join(lines)}, "extra": {"lines": lines}},
        {},
    )

    left = ['raise Lost(f"[removed]', "library.errors.Lost", "Tried again: [removed]", lines[-1]]
    assert event["logentry"]["message"] == line_break.join(left)
    assert event["extra"]["lines"] == left


@pytest.mark.parametrize("line_break", ["\n", "\\n"], ids=["a line break", "one that repr() wrote"])
def test_a_text_of_several_lines_that_was_cut_short_takes_all_that_follows(before_send, line_break):
    """It can go on behind a line break: where it ends cannot be told."""
    text = f"(library.Refused) The statement was refused{line_break}[parameters: ('{ADDRESS}', 'men')]"
    line = f"Not saved: {text[:-9]}{line_break}The next line"
    values = [{"type": "Refused", "module": "library.errors", "value": text}]

    event = before_send({"exception": {"values": values}, "logentry": {"message": line}}, {})

    assert event["logentry"]["message"] == "Not saved: [removed]"


def test_a_short_text_is_not_taken_out_of_the_middle_of_words(before_send):
    """A library's error can say as little as "0": what the line says otherwise stays readable."""
    values = [{"type": "Odd", "module": "library.errors", "value": "10"}, {"type": "ValueError", "value": "10 of 100"}]
    line = {"message": "Failed after 100 s in v10: 10", "formatted": "Failed after 100 s in v10: 10", "params": ["10"]}

    event = before_send({"exception": {"values": values}, "logentry": line}, {})

    assert event["exception"]["values"][1]["value"] == "[removed] of 100"
    assert event["logentry"] == {
        "message": "Failed after 100 s in v10: [removed]",
        "formatted": "Failed after 100 s in v10: [removed]",
        "params": ["[removed]"],
    }


# ---------------------------------------------------------------------------
# describe_exception() and describe_traceback(): the same rule, for the log and the alerts
# ---------------------------------------------------------------------------


def caught(function) -> BaseException:
    try:
        function()
    except BaseException as error:
        return error
    raise AssertionError("nothing was raised")


@pytest.mark.parametrize(("fails", "type_name"), LIBRARY_ERRORS)
def test_a_librarys_error_is_described_by_its_type(core_modules, fails, type_name):
    describe = core_modules.sentry.describe_exception

    assert describe(caught(fails)) == type_name


def test_pythons_errors_and_our_own_are_described_with_their_texts(core_modules):
    describe = core_modules.sentry.describe_exception
    library_error = caught(refused_search)

    assert describe(ValueError("plain")) == "ValueError: plain"
    assert describe(KeyError("name")) == "KeyError: 'name'"
    assert describe(TimeoutError()) == "TimeoutError"
    assert describe(StoreError("Your store returned an error.")) == "StoreError: Your store returned an error."

    def ours():
        raise StoreError(f"The search failed: {library_error}") from library_error

    assert describe(caught(ours)) == "StoreError: The search failed: [removed]"


def test_an_error_whose_text_cannot_be_read_is_described_by_its_type(core_modules):
    class Unreadable(ValueError):
        def __str__(self):
            raise RuntimeError("no text")

    Unreadable.__module__, Unreadable.__qualname__ = "services.errors", "Unreadable"

    assert core_modules.sentry.describe_exception(Unreadable()) == "Unreadable"
    assert core_modules.sentry.describe_traceback(Unreadable()) == "services.errors.Unreadable\n"


def _python_chain():
    try:
        try:
            {}["name"]
        except KeyError as error:
            raise ValueError("no name") from error
    except ValueError:
        raise RuntimeError("not saved")  # chained by the except block


def test_a_traceback_of_pythons_errors_reads_as_python_prints_it(core_modules):
    error = caught(_python_chain)

    assert core_modules.sentry.describe_traceback(error) == "".join(traceback.format_exception(error))


@pytest.mark.parametrize(("fails", "type_name"), LIBRARY_ERRORS)
def test_a_traceback_keeps_its_frames_and_no_librarys_text(core_modules, fails, type_name):
    def ours():
        try:
            fails()
        except Exception as error:
            raise StoreError(f"The account was not saved: {error}") from error

    error = caught(ours)
    printed, described = "".join(traceback.format_exception(error)), core_modules.sentry.describe_traceback(error)

    # the frames (file, line, function), the chained exception's included, are Python's own words
    frames = [line for line in printed.splitlines() if line.startswith('  File "')]
    assert len(frames) >= 3
    assert [line for line in described.splitlines() if line.startswith('  File "')] == frames
    assert "The above exception was the direct cause of the following exception:" in described
    assert f"{type(error.__cause__).__module__}.{type_name}" in described.splitlines()
    assert (
        described.splitlines()[-1] == "services.integration.exceptions.StoreError: The account was not saved: [removed]"
    )
    for secret in SECRETS:
        assert secret in printed or secret not in described
        assert secret not in described


def test_a_traceback_shows_the_members_of_a_group_and_survives_a_loop(core_modules):
    first, second = caught(refused_search), StoreError("no store")
    second.__cause__ = second  # a chain that ends in itself
    group = caught(lambda: (_ for _ in ()).throw(ExceptionGroup("two jobs failed", [first, second])))

    described = core_modules.sentry.describe_traceback(group)

    assert "ExceptionGroup: two jobs failed (2 sub-exceptions)" in described
    assert "in refused_search" in described
    assert "httpx.HTTPStatusError" in described
    assert "services.integration.exceptions.StoreError: no store" in described
    assert API_KEY not in described


def test_a_long_chain_is_described_whole(core_modules):
    error = ValueError("the first")
    for number in range(3000):
        error, cause = ValueError(f"number {number}"), error
        error.__cause__ = cause

    lines = core_modules.sentry.describe_traceback(error).splitlines()

    assert lines[0] == "ValueError: the first"
    assert lines[-1] == "ValueError: number 2999"


# ---------------------------------------------------------------------------
# configure_sentry()
# ---------------------------------------------------------------------------


def test_a_failed_start_is_logged_by_its_type(core_modules, monkeypatch):
    def fails(**options):
        raise RuntimeError(f"cannot use {options['dsn']}")

    lines = []
    monkeypatch.setattr(core_modules.sentry.sentry_sdk, "init", fails)
    monkeypatch.setattr(
        core_modules.sentry, "logger", SimpleNamespace(warning=lambda event, **fields: lines.append((event, fields)))
    )

    core_modules.sentry.configure_sentry()

    assert lines == [("Sentry initialization failed", {"error_type": "RuntimeError"})]
