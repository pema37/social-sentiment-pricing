"""
Tokens in request paths are kept out of the logs and of Sentry events (fixed 2026-12-10).

The WebSocket endpoints take the JWT in the query string (?token=...). uvicorn logs every
handshake with its path and query string on "uvicorn.error" ('%s - "WebSocket %s"
[accepted]'), and Sentry reports a request's query string as it came: until 2026-12-10
each connection wrote a valid token into both.

  * the TokenRedactingFilter replaces the value of token=... (access_token=..., in any
    case) in a record's message, and leaves a record without one as it is. It redacts the
    arguments in place, so that a formatter that reads them itself (uvicorn's access
    formatter) still can, and a structlog event stays the dict that the root handler's
    formatter renders;
  * core.logging.configure_logging() puts one on each logger that writes request paths
    (once, however often it runs) and on its root handler;
  * core.sentry's _before_send and _before_send_transaction redact the token in the
    event's request query string and URL, and still drop what they dropped.

core/logging.py and core/sentry.py are loaded from their files on conftest's mocked settings.
"""

import asyncio
import gc
import importlib.util
import io
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import structlog
from uvicorn.logging import AccessFormatter, DefaultFormatter

CORE = Path(__file__).resolve().parents[1] / "core"

TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyLTEifQ.c2lnbmF0dXJl"
HANDSHAKE = '%s - "WebSocket %s" [accepted]'  # what uvicorn logs on "uvicorn.error"
REQUEST_PATH_LOGGERS = ("uvicorn.error", "uvicorn.access", "uvicorn.asgi")
HTTP_CLIENT_LOGGERS = ("httpx", "httpcore", "httpx2", "httpcore2")


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def core_logging(mock_core_config):
    settings = mock_core_config.settings
    settings.LOG_LEVEL, settings.LOG_FORMAT = "INFO", "json"
    settings.APP_NAME, settings.APP_VERSION, settings.ENVIRONMENT = "actualprice", "test", "test"
    return load("logging_redaction_tests_core_logging", CORE / "logging.py")


@pytest.fixture
def logging_left_as_it_was():
    """configure_logging() changes the process: put the loggers it touches and structlog back."""
    names = ("", "uvicorn", *REQUEST_PATH_LOGGERS, "asyncio", "sqlalchemy.engine", *HTTP_CLIENT_LOGGERS)
    saved = {
        name: (
            list(logging.getLogger(name).handlers),
            list(logging.getLogger(name).filters),
            logging.getLogger(name).level,
            logging.getLogger(name).propagate,
        )
        for name in names
    }
    structlog_config = structlog.get_config() if structlog.is_configured() else None
    yield
    for name, (handlers, filters, level, propagate) in saved.items():
        logger = logging.getLogger(name)
        logger.handlers[:] = handlers
        logger.filters[:] = filters
        logger.setLevel(level)
        logger.propagate = propagate
    if structlog_config is None:
        structlog.reset_defaults()
    else:
        structlog.configure(**structlog_config)


class Capture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def handshake_record(path: str) -> logging.LogRecord:
    return logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, HANDSHAKE, ("127.0.0.1:52000", path), None)


# =====================================================================
# The filter
# =====================================================================


def test_the_token_of_a_websocket_handshake_is_redacted(core_logging):
    record = handshake_record(f"/api/v1/ws/prices?token={TOKEN}&channel=prices")

    assert core_logging.TokenRedactingFilter().filter(record) is True
    assert record.getMessage() == (
        '127.0.0.1:52000 - "WebSocket /api/v1/ws/prices?token=[REDACTED]&channel=prices" [accepted]'
    )
    assert (record.msg, record.args) == (
        HANDSHAKE,
        ("127.0.0.1:52000", "/api/v1/ws/prices?token=[REDACTED]&channel=prices"),
    )


def test_an_access_line_keeps_the_arguments_uvicorns_formatter_unpacks(core_logging):
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:52000", "GET", f"/api/v1/auth/verify-email?token={TOKEN}", "1.1", 200),
        None,
    )

    core_logging.TokenRedactingFilter().filter(record)

    formatter = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False)
    assert (
        formatter.format(record) == '127.0.0.1:52000 - "GET /api/v1/auth/verify-email?token=[REDACTED] HTTP/1.1" 200 OK'
    )


@pytest.mark.parametrize(
    ("msg", "args", "message"),
    [
        (f"connect /ws?token={TOKEN}", (), "connect /ws?token=[REDACTED]"),  # in the msg itself
        ("connect /ws?token=%s", (TOKEN,), "connect /ws?token=[REDACTED]"),  # its value an argument of its own
        ("%(path)s rejected", ({"path": f"/ws?token={TOKEN}"},), "/ws?token=[REDACTED] rejected"),  # by name
    ],
)
def test_a_token_anywhere_in_the_message_is_redacted(core_logging, msg, args, message):
    record = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, msg, args, None)

    core_logging.TokenRedactingFilter().filter(record)

    assert record.getMessage() == message


def test_a_record_without_a_token_is_left_as_it_is(core_logging):
    record = handshake_record("/api/v1/ws/prices?channel=prices")
    msg, args = record.msg, record.args

    assert core_logging.TokenRedactingFilter().filter(record) is True
    assert (record.msg, record.args) == (msg, args)


def test_a_record_whose_message_cannot_be_formatted_is_passed_on(core_logging):
    record = logging.LogRecord("uvicorn.error", logging.INFO, __file__, 1, "%s and %s", ("one",), None)

    assert core_logging.TokenRedactingFilter().filter(record) is True
    assert record.args == ("one",)


@pytest.mark.parametrize(
    ("text", "redacted"),
    [
        (f"/ws?token={TOKEN}", "/ws?token=[REDACTED]"),
        (f"/ws?channel=alerts&token={TOKEN}", "/ws?channel=alerts&token=[REDACTED]"),
        (f"/callback?access_token={TOKEN}&state=1", "/callback?access_token=[REDACTED]&state=1"),
        (f"/ws?Token={TOKEN} HTTP/1.1", "/ws?Token=[REDACTED] HTTP/1.1"),
        (f"{{'query_string': b'token={TOKEN}'}}", "{'query_string': b'token=[REDACTED]'}"),
        (f'"GET /ws?token={TOKEN}"', '"GET /ws?token=[REDACTED]"'),
        ("/ws?tokens=3", "/ws?tokens=3"),
        ("/ws?token=[REDACTED]", "/ws?token=[REDACTED]"),
    ],
)
def test_redact_tokens(core_logging, text, redacted):
    assert core_logging.redact_tokens(text) == redacted


# =====================================================================
# configure_logging()
# =====================================================================


@pytest.mark.usefixtures("logging_left_as_it_was")
def test_configure_logging_redacts_the_handshakes_uvicorn_logs(core_logging):
    capture = Capture()
    uvicorn = logging.getLogger("uvicorn")  # where uvicorn's own handler sits ("uvicorn.error" propagates to it)
    uvicorn.addHandler(capture)
    uvicorn.setLevel(logging.INFO)

    core_logging.configure_logging()
    logging.getLogger("uvicorn.error").info(HANDSHAKE, "127.0.0.1:52000", f"/api/v1/ws/alerts?token={TOKEN}")

    assert capture.messages == ['127.0.0.1:52000 - "WebSocket /api/v1/ws/alerts?token=[REDACTED]" [accepted]']


@pytest.mark.usefixtures("logging_left_as_it_was")
def test_a_structlog_event_is_still_rendered_with_its_token_redacted(core_logging, capsys):
    core_logging.configure_logging()
    structlog.get_logger("logging_redaction_tests").info("ws connected", path=f"/api/v1/ws/prices?token={TOKEN}")

    out, err = capsys.readouterr()
    [line] = [json.loads(line) for line in out.splitlines() if "ws connected" in line]
    assert line["path"] == "/api/v1/ws/prices?token=[REDACTED]"
    assert TOKEN not in out
    assert "Logging error" not in err


@pytest.mark.usefixtures("logging_left_as_it_was")
def test_configure_logging_adds_one_filter_per_logger_however_often_it_runs(core_logging):
    core_logging.configure_logging()
    core_logging.configure_logging()

    for name in REQUEST_PATH_LOGGERS:
        filters = [f for f in logging.getLogger(name).filters if getattr(f, "redacts_tokens", False)]
        assert len(filters) == 1, name
    [root_handler] = logging.getLogger().handlers
    assert any(isinstance(f, core_logging.TokenRedactingFilter) for f in root_handler.filters)


@pytest.mark.usefixtures("logging_left_as_it_was")
@pytest.mark.parametrize("name", HTTP_CLIENT_LOGGERS)
def test_an_http_client_logs_warnings_but_no_line_per_request(core_logging, capsys, name):
    """httpx2 and httpcore2 are what google-genai 3 and openai 3 send their requests with (2026-12-23)."""
    core_logging.configure_logging()
    logging.getLogger(name).info("HTTP Request: POST https://api.example/v1/models")
    logging.getLogger(name).warning("the connection was closed")

    out, _ = capsys.readouterr()
    assert "HTTP Request" not in out
    assert "the connection was closed" in out


# =====================================================================
# The arguments of a line (BUG-832)
# =====================================================================


@pytest.mark.usefixtures("logging_left_as_it_was")
@pytest.mark.parametrize(
    ("line", "text"),
    [
        (("Scout phase failed: %s (attempt %d)", "HTTP 500", 2), "Scout phase failed: HTTP 500 (attempt 2)"),
        (("Migration run: %s", {"dead": 1, "migrated": 2}), "Migration run: {'dead': 1, 'migrated': 2}"),
        (("Migration run: %s", {}), "Migration run: {}"),
        (("%(dead)d of %(all)d stores", {"dead": 1, "all": 3}), "1 of 3 stores"),
        (("At 100% now",), "At 100% now"),
        (("connected: %s", f"/ws?token={TOKEN}"), "connected: /ws?token=[REDACTED]"),
        (("connected with token=%s", TOKEN), "connected with token=[REDACTED]"),
        (("connected with %s=%s", "token", TOKEN), "connected with token=[REDACTED]"),
    ],
    ids=[
        "arguments",
        "one dict",
        "an empty dict",
        "names",
        "none",
        "a token",
        "a token after its name",
        "a token and its name",
    ],
)
def test_a_structured_line_has_its_arguments_in_its_text(core_logging, capsys, line, text):
    """As a standard logger's: the text said "%s", and the values stood beside it."""
    core_logging.configure_logging()
    structlog.get_logger("logging_redaction_tests").info(*line, store="4711")
    logging.getLogger("logging_redaction_tests").info(*line)

    out, err = capsys.readouterr()
    structured, standard = (json.loads(line) for line in out.splitlines())
    assert structured["event"] == standard["event"] == text
    assert structured["store"] == "4711"
    assert "positional_args" not in structured
    assert TOKEN not in out and "Logging error" not in err


@pytest.mark.usefixtures("logging_left_as_it_was")
@pytest.mark.parametrize(
    "line", [("%s of %s", "one"), ("%d stores", "no"), ("no place", "one"), ("no place", {"dead": 1}), (5, "one")]
)
def test_a_structured_line_whose_arguments_do_not_fit_shows_both(core_logging, capsys, line):
    core_logging.configure_logging()
    structlog.get_logger("logging_redaction_tests").info(*line)

    out, err = capsys.readouterr()
    shown = json.loads(out)
    assert (shown["event"], shown["positional_args"]) == (line[0], [line[1]])
    assert "Logging error" not in err


@pytest.mark.usefixtures("logging_left_as_it_was")
def test_a_structured_line_with_a_field_of_that_name_is_written(core_logging, capsys):
    core_logging.configure_logging()
    structlog.get_logger("logging_redaction_tests").info("Two stores failed", positional_args=2)

    out, err = capsys.readouterr()
    assert json.loads(out)["positional_args"] == 2 and "Logging error" not in err


@pytest.mark.usefixtures("logging_left_as_it_was")
def test_a_token_in_an_argument_that_does_not_fit_is_redacted(core_logging, capsys):
    core_logging.configure_logging()
    structlog.get_logger("logging_redaction_tests").info("connected", f"/ws?token={TOKEN}", 2)

    assert json.loads(capsys.readouterr().out)["positional_args"] == ["/ws?token=[REDACTED]", 2]


@pytest.mark.usefixtures("logging_left_as_it_was")
def test_no_argument_that_may_be_the_token_is_shown_when_they_do_not_fit(core_logging, capsys):
    core_logging.configure_logging()
    structlog.get_logger("logging_redaction_tests").info("connected with token=%s, attempt %d", TOKEN)

    out = capsys.readouterr().out
    assert TOKEN not in out and json.loads(out)["positional_args"] == "[REDACTED]"


@pytest.mark.usefixtures("logging_left_as_it_was")
def test_a_structured_line_on_the_console_has_its_arguments_in_its_text(core_logging, mock_core_config, capsys):
    mock_core_config.settings.LOG_FORMAT = "console"
    core_logging.configure_logging()
    structlog.get_logger("logging_redaction_tests").info("%d stores left", 3)

    out, _ = capsys.readouterr()
    assert "3 stores left" in out and "positional_args" not in out


# =====================================================================
# The exception of a line (BUG-941)
# =====================================================================


def fail(text: str):
    raise ValueError(text)


def standard(error):
    logging.getLogger("logging_redaction_tests").exception("The sync failed")


def standard_given_the_exception(error):
    logging.getLogger("logging_redaction_tests").error("The sync failed", exc_info=error)


def structured(error):
    structlog.get_logger("logging_redaction_tests").exception("The sync failed")


def structured_given_the_exception(error):
    structlog.get_logger("logging_redaction_tests").error("The sync failed", exc_info=error)


def line_of(capsys) -> dict:
    out, err = capsys.readouterr()
    assert "Logging error" not in err
    [line] = [json.loads(line) for line in out.splitlines() if "The sync failed" in line]
    return line


@pytest.mark.usefixtures("logging_left_as_it_was", "core_sentry_of_the_app")
@pytest.mark.parametrize(
    "log",
    [standard, standard_given_the_exception, structured, structured_given_the_exception],
    ids=lambda f: f.__name__,
)
def test_a_line_logged_with_its_exception_says_where_it_happened(core_logging, capsys, log):
    core_logging.configure_logging()
    try:
        fail(f"no answer to /ws?token={TOKEN}")
    except ValueError as error:
        log(error)

    line = line_of(capsys)
    told = line["exception"].splitlines()
    assert told[0] == "Traceback (most recent call last):"
    assert any("test_logging_redaction.py" in place and "in fail" in place for place in told)
    assert told[-1] == "ValueError: no answer to /ws?token=[REDACTED]"
    assert "exc_info" not in line


@pytest.mark.usefixtures("logging_left_as_it_was", "core_sentry_of_the_app")
def test_a_librarys_text_stays_out_of_the_line(core_logging, capsys):
    """It can hold what the library was given: a statement's parameters, a URL with its key (BUG-711)."""
    core_logging.configure_logging()
    library_error = type("DatabaseError", (Exception,), {"__module__": "some_library"})("owner@example.com is taken")
    logging.getLogger("logging_redaction_tests").error("The sync failed", exc_info=library_error)

    line = line_of(capsys)
    assert line["exception"].strip() == "some_library.DatabaseError"
    assert "owner@example.com" not in json.dumps(line)


@pytest.mark.usefixtures("logging_left_as_it_was", "core_sentry_of_the_app")
@pytest.mark.parametrize("exc_info", [True, False])  # True: outside an except block
def test_a_line_without_an_exception_has_no_such_field(core_logging, capsys, exc_info):
    core_logging.configure_logging()
    for get_logger in (logging.getLogger, structlog.get_logger):
        get_logger("logging_redaction_tests").error("The sync failed", exc_info=exc_info)
        assert "exception" not in line_of(capsys)


@pytest.mark.usefixtures("logging_left_as_it_was")
def test_the_line_is_not_lost_when_the_exception_cannot_be_described(core_logging, capsys, monkeypatch):
    monkeypatch.setitem(sys.modules, "core.sentry", SimpleNamespace(describe_traceback=lambda error: fail("broken")))
    core_logging.configure_logging()
    logging.getLogger("logging_redaction_tests").error("The sync failed", exc_info=KeyError("x"))

    assert line_of(capsys)["exception"] == "KeyError"


@pytest.mark.usefixtures("logging_left_as_it_was", "core_sentry_of_the_app")
def test_uvicorns_line_for_an_exception_that_left_the_application(core_logging):
    """uvicorn prints it with a handler of its own, which wrote the library's whole text (BUG-1135)."""
    printed, records = io.StringIO(), []
    handler = logging.StreamHandler(printed)
    handler.setFormatter(DefaultFormatter("%(levelprefix)s %(message)s", use_colors=False))
    handler.addFilter(lambda record: records.append(record) or True)
    logging.getLogger("uvicorn").addHandler(handler)
    core_logging.configure_logging()
    core_logging.configure_logging()
    library_error = type("DatabaseError", (Exception,), {"__module__": "some_library"})("owner@example.com is taken")

    def endpoint():
        raise RuntimeError(f"refused /ws?token={TOKEN}") from library_error

    try:
        endpoint()
    except RuntimeError as error:
        logging.getLogger("uvicorn.error").error("Exception in ASGI application\n", exc_info=error)

        assert records[0].exc_info[1] is error  # for Sentry's logging integration
    told = printed.getvalue().splitlines()
    assert told[0].endswith("Exception in ASGI application")
    assert "some_library.DatabaseError" in told
    assert any("test_logging_redaction.py" in place and "in endpoint" in place for place in told)
    assert told[-1] == "RuntimeError: refused /ws?token=[REDACTED]"
    assert "owner@example.com" not in printed.getvalue()
    [_only_one] = [f for f in logging.getLogger("uvicorn.error").filters if hasattr(f, "describes_tracebacks")]


@pytest.mark.usefixtures("logging_left_as_it_was", "core_sentry_of_the_app")
def test_asyncios_line_for_the_exception_of_a_task_that_nobody_awaited(core_logging, capsys):
    """Its message shows the task, and with it what the exception says (BUG-1135)."""
    core_logging.configure_logging()
    library_error = type("DatabaseError", (Exception,), {"__module__": "some_library"})("owner@example.com is taken")

    async def search():
        raise library_error

    async def forget_a_search():
        asyncio.create_task(search())  # noqa: RUF006  nobody keeps it
        await asyncio.sleep(0)
        gc.collect()

    asyncio.run(forget_a_search())

    out, _ = capsys.readouterr()
    [line] = [json.loads(line) for line in out.splitlines() if "never retrieved" in line]
    assert "exception=DatabaseError>" in line["event"]
    assert line["exception"].splitlines()[-1] == "some_library.DatabaseError"
    assert "owner@example.com" not in out


# =====================================================================
# Sentry
# =====================================================================


@pytest.fixture
def core_sentry_of_the_app(core_sentry, monkeypatch):
    """core/sentry.py from its file, where core/logging.py imports it from."""
    monkeypatch.setitem(sys.modules, "core.sentry", core_sentry)


@pytest.fixture
def core_sentry(core_logging, monkeypatch):
    monkeypatch.setitem(sys.modules, "core.logging", core_logging)
    return load("logging_redaction_tests_core_sentry", CORE / "sentry.py")


@pytest.mark.parametrize("hook", ["_before_send", "_before_send_transaction"])
def test_sentry_events_carry_no_token(core_sentry, hook):
    event = {
        "transaction": "websocket_prices",
        "request": {
            "url": f"wss://api.actualprice.test/api/v1/ws/prices?token={TOKEN}",
            "query_string": f"token={TOKEN}&channel=prices",
            "headers": {"host": "api.actualprice.test"},
        },
    }

    result = getattr(core_sentry, hook)(event, {})

    assert result["request"] == {
        "url": "wss://api.actualprice.test/api/v1/ws/prices?token=[REDACTED]",
        "query_string": "token=[REDACTED]&channel=prices",
        "headers": {"host": "api.actualprice.test"},
    }


@pytest.mark.parametrize(
    ("query_string", "scrubbed"),
    [
        (f"token={TOKEN}".encode(), "token=[REDACTED]"),
        ({"token": TOKEN, "page": "2"}, {"token": "[REDACTED]", "page": "2"}),
        ([["access_token", TOKEN], ["page", "2"]], [["access_token", "[REDACTED]"], ["page", "2"]]),
        ("page=2", "page=2"),
    ],
)
def test_every_form_of_query_string_is_scrubbed(core_sentry, query_string, scrubbed):
    event = core_sentry._before_send({"request": {"query_string": query_string}}, {})

    assert event["request"]["query_string"] == scrubbed


def test_an_event_without_a_request_is_sent_as_it_is(core_sentry):
    event = {"message": "something happened", "level": "error"}

    assert core_sentry._before_send(dict(event), {}) == event


def test_what_was_dropped_is_still_dropped(core_sentry):
    class HTTPException(Exception):
        status_code = 404

    error = HTTPException()
    request = {"request": {"query_string": f"token={TOKEN}"}}

    assert core_sentry._before_send(request, {"exc_info": (HTTPException, error, None)}) is None


@pytest.mark.parametrize(
    ("path", "kept"),
    [
        ("/health", False),
        ("/health/", False),
        ("/health/ready", False),
        ("/healthy-snacks", True),
        ("/api/v1/integrations/123/health", True),
    ],
)
def test_a_health_check_is_no_transaction(core_sentry, path, kept):
    event = {
        "transaction": "api.v1.routes.health.readiness_probe",
        "request": {"url": f"https://api.actualprice.test{path}"},
    }

    assert (core_sentry._before_send_transaction(event, {}) is not None) is kept


@pytest.mark.parametrize("request_part", [{}, {"request": None}, {"request": {"url": None}}])
def test_a_transaction_without_an_address_is_kept(core_sentry, request_part):
    """A job's has none."""
    event = {"transaction": "workers.tasks.sync_tasks.sync_integration_products", **request_part}

    assert core_sentry._before_send_transaction(event, {}) is event
