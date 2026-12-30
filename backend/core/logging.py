# backend/core/logging.py
"""
Structured logging configuration with correlation IDs for request tracing.

FIX (2026-12-10): tokens in request paths are redacted (TokenRedactingFilter). The
WebSocket endpoints take the JWT in the query string (?token=...), and uvicorn logs
every handshake with its path and query string: each connection wrote a valid token
into the logs, and into the Sentry breadcrumbs made from them.

FIX (2026-12-24): a JSON line logged with its exception (logger.exception) has the traceback
(describe_logged_exception, BUG-941). It had `<traceback object at 0x...>`, or only `true`.

FIX (2026-12-29): so has uvicorn's line for an exception that left the application
(DescribedTracebackFilter, BUG-1135). It had the exception's whole text, and so did asyncio's line
for the exception of a task that nobody awaited.

FIX (2026-12-29): a line that a structlog logger writes with arguments ("... %s", value) has them in
its text (put_in_the_arguments, BUG-832). The text said "%s", and the values stood beside it.
"""

import logging
import re
import sys
import uuid
from contextlib import suppress
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

import structlog

from core.config import settings

if TYPE_CHECKING:
    from structlog.types import Processor

# Context variable for request correlation ID
correlation_id_ctx: ContextVar[str] = ContextVar("correlation_id", default="")

REDACTED = "[REDACTED]"

# The value of a token passed in a query string: token=..., also access_token=... and the
# like. It ends at the next parameter, at whitespace, at a quote (a path inside a quoted
# log message or a repr) or at a fragment. A value already redacted does not match.
_TOKEN_IN_QUERY = re.compile(rf"(token=)(?!{re.escape(REDACTED)})[^&\s\"'#]+", re.IGNORECASE)

# The loggers that write request paths with their query strings: uvicorn's handshake and
# connection lines (and the websockets library's, which uvicorn routes through
# "uvicorn.error"), its access lines, and its ASGI trace.
_REQUEST_PATH_LOGGERS = ("uvicorn.error", "uvicorn.access", "uvicorn.asgi")


def redact_tokens(text: str) -> str:
    """text with the value of every token=<value> in it replaced by [REDACTED]."""
    return _TOKEN_IN_QUERY.sub(lambda match: match.group(1) + REDACTED, text)


def _traceback_to_tell(error: BaseException) -> str:
    """The error's traceback, with the texts that core/sentry.py lets an event tell; only its type when that fails."""
    try:
        from core.sentry import describe_traceback  # it imports this module

        return redact_tokens(describe_traceback(error))
    except Exception:  # the line itself must not be lost
        return type(error).__name__


def _exception_to_tell(error: BaseException) -> str:
    """The error's type, with the text that core/sentry.py lets an event tell; only its type when that fails."""
    try:
        from core.sentry import describe_exception  # it imports this module

        return redact_tokens(describe_exception(error))
    except Exception:  # the line itself must not be lost
        return type(error).__name__


def _redacted_values(values: Any) -> Any:
    """
    Log arguments (a tuple or a dict) or a structlog event dict with token=<value> redacted
    in their text values, keeping their shape; the same object when there is nothing to redact.
    """
    if isinstance(values, tuple):
        items = enumerate(values)
    elif isinstance(values, dict):
        items = values.items()
    else:
        return values
    changed = {
        key: redact_tokens(value) for key, value in items if isinstance(value, str) and _TOKEN_IN_QUERY.search(value)
    }
    if not changed:
        return values
    if isinstance(values, tuple):
        return tuple(changed.get(index, value) for index, value in enumerate(values))
    return {**values, **changed}


def _redacted_line(line: dict[str, Any]) -> dict[str, Any]:
    """A structlog event dict with token=<value> redacted in its text values and in its %-arguments."""
    text, arguments = line.get("event"), line.get("positional_args")
    if arguments and isinstance(text, str) and _TOKEN_IN_QUERY.search(text):
        # "token=%s": the value is an argument, which says nothing by itself of what it is
        line = put_in_the_arguments(None, "", {**line})
        if "positional_args" in line:  # they do not fit the text
            line["positional_args"] = REDACTED
    elif (redacted := _redacted_values(arguments)) is not arguments:
        line = {**line, "positional_args": redacted}
    return _redacted_values(line)


class TokenRedactingFilter(logging.Filter):
    """
    Redacts token=<value> in the records it sees; drops nothing.

    A record is changed only when it holds a token. Its arguments are redacted one by one,
    keeping their shape: uvicorn passes the path as an argument, and its access formatter
    unpacks the arguments itself. Only when the token is not in an argument of its own (it
    is in the msg, or its value is an argument of its own after a "token=" in the msg) does
    the msg become the formatted message, redacted, with no arguments. The event dict of a
    structlog record, which the root handler's formatter renders itself, stays a dict; its
    text and its arguments are treated the same way.

    On a logger, a filter sees the records made on that logger, before any handler and
    before Sentry's logging integration, which reads the records as the logger hands them
    to its handlers. A record propagated from a child logger is not filtered again.
    """

    redacts_tokens = True  # marks the filter, so that configure_logging adds it only once

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, dict):
            record.msg = _redacted_line(record.msg)
            return True
        try:
            message = record.getMessage()
        except Exception:
            return True  # a message that cannot be formatted is left to the handler's error path
        if not _TOKEN_IN_QUERY.search(message):
            return True
        record.args = _redacted_values(record.args)
        try:
            redacted_in_place = not _TOKEN_IN_QUERY.search(record.getMessage())
        except Exception:
            redacted_in_place = False
        if not redacted_in_place:
            record.msg, record.args = redact_tokens(message), ()
        return True


class DescribedTracebackFilter(logging.Filter):
    """
    Gives a record with an exception the traceback that may be told of it, as the text the standard
    library's formatters print in place of their own; drops nothing.

    uvicorn has handlers of its own. Its line "Exception in ASGI application", for an exception that
    left the application (of a WebSocket endpoint, of an answer already begun), printed the
    exception's whole text: a statement with its values, a URL with its key. asyncio's line "Task
    exception was never retrieved" has it in its message, as the task's repr() gives it. The
    exception itself stays on the record, for Sentry's logging integration.
    """

    describes_tracebacks = True  # marks the filter, so that configure_logging adds it only once

    def filter(self, record: logging.LogRecord) -> bool:
        error = record.exc_info[1] if isinstance(record.exc_info, tuple) and len(record.exc_info) == 3 else None
        if error is not None:
            record.exc_text = _traceback_to_tell(error).rstrip()
            with suppress(Exception):  # an exception that has no repr()
                if isinstance(record.msg, str) and (said := repr(error)) in record.msg:
                    record.msg = record.msg.replace(said, _exception_to_tell(error))
        return True


def install_described_tracebacks() -> None:
    """Add a DescribedTracebackFilter to the loggers uvicorn and asyncio report errors on (once)."""
    for name in ("uvicorn.error", "asyncio"):
        logger = logging.getLogger(name)
        if not any(getattr(f, "describes_tracebacks", False) for f in logger.filters):
            logger.addFilter(DescribedTracebackFilter())


def install_token_redaction() -> None:
    """Add a TokenRedactingFilter to each logger that writes request paths (once)."""
    for name in _REQUEST_PATH_LOGGERS:
        logger = logging.getLogger(name)
        if not any(getattr(f, "redacts_tokens", False) for f in logger.filters):
            logger.addFilter(TokenRedactingFilter())


def get_correlation_id() -> str:
    """Get current correlation ID or generate new one."""
    cid = correlation_id_ctx.get()
    if not cid:
        cid = str(uuid.uuid4())[:8]
        correlation_id_ctx.set(cid)
    return cid


def set_correlation_id(cid: str) -> None:
    """Set correlation ID for current context."""
    correlation_id_ctx.set(cid)


def add_correlation_id(logger: logging.Logger, method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """Add correlation ID to log event."""
    event_dict["correlation_id"] = get_correlation_id()
    return event_dict


def add_app_context(logger: logging.Logger, method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """Add application context to log event."""
    event_dict["app"] = settings.APP_NAME
    event_dict["version"] = settings.APP_VERSION
    event_dict["environment"] = settings.ENVIRONMENT
    return event_dict


def arguments_of(event_dict: dict[str, Any]) -> Any:
    """The %-arguments a structlog line was logged with, by the standard library's rule: one dict is their names."""
    arguments = event_dict.get("positional_args", ())
    return arguments[0] if len(arguments) == 1 and isinstance(arguments[0], dict) and arguments[0] else arguments


def with_arguments(text: str, arguments: Any) -> str:
    """
    `text % arguments`. A dict whose names the text does not use needs a place of its own there: `%`
    says nothing of one that has none, and the line would lose it.
    """
    return text % ((arguments,) if isinstance(arguments, dict) and "%(" not in text else arguments)


def put_in_the_arguments(logger: logging.Logger | None, method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """
    A line's %-arguments in its text, as the standard library puts them. Only when the line is written:
    until then its record keeps both, and Sentry groups its events by the text (core/sentry.py).
    """
    with suppress(Exception):  # where they do not fit, the line shows both
        if arguments := arguments_of(event_dict):
            event_dict["event"] = redact_tokens(with_arguments(event_dict["event"], arguments))
            del event_dict["positional_args"]
    return event_dict


def describe_logged_exception(logger: logging.Logger, method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
    """
    The exception a line was logged with, as `exception`: its traceback, with the texts that
    core/sentry.py lets an event tell (a library's text can hold what the library was given).
    """
    exc_info = event_dict.pop("exc_info", None)
    if exc_info and not isinstance(exc_info, (BaseException, tuple)):  # True: the one being handled
        exc_info = sys.exc_info()
    error = exc_info[1] if isinstance(exc_info, tuple) else exc_info
    if isinstance(error, BaseException):  # not exc_info=False
        event_dict["exception"] = _traceback_to_tell(error)
    return event_dict


def configure_logging() -> None:
    """Configure structured logging for the application."""

    # Determine log level
    log_level = getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)

    # Common processors
    shared_processors: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.UnicodeDecoder(),
        add_correlation_id,
        add_app_context,
    ]

    # Format-specific processors
    if settings.LOG_FORMAT == "json":
        # JSON format for production
        rendering = [put_in_the_arguments, describe_logged_exception, structlog.processors.JSONRenderer()]
    else:
        # Console format for development; it prints an exception itself
        rendering = [put_in_the_arguments, structlog.dev.ConsoleRenderer(colors=True)]

    structlog.configure(
        processors=[*shared_processors, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    # Configure standard library logging
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            *rendering,
        ],
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    # Whatever reaches the root handler from any logger, too
    handler.addFilter(TokenRedactingFilter())

    # Configure root logger
    root_logger = logging.getLogger()
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    root_logger.setLevel(log_level)

    # Quiet noisy loggers
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    # Their successors: google-genai 3 and openai 3 send every request with httpx2
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("httpcore2").setLevel(logging.WARNING)
    # Its warning for every request over a limit names the visitor's address (BUG-166); the
    # request's own line (core/middleware.py) has the 429
    logging.getLogger("slowapi").setLevel(logging.ERROR)

    # No tokens from request paths in the logs (uvicorn has configured its loggers by now)
    install_token_redaction()
    install_described_tracebacks()


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """Get a structured logger instance."""
    return structlog.get_logger(name)
