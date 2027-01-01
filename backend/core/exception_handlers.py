# backend/core/exception_handlers.py
"""
Global exception handlers with alerting for critical errors.

FIX (2026-12-23): the log lines and the alerts tell of an exception what core/sentry.py lets an
event tell (BUG-711): its type, and its text only if it is one of Python's own or this
application's. They had str(exc) of every exception and a traceback that ends with it, and a
library's text holds what the library was given: a statement's parameters, a URL with its key.
"""

from traceback import walk_tb
from typing import Any

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm.exc import ObjectDeletedError, StaleDataError

from core.alerting import alert_critical, alert_error
from core.config import settings
from core.logging import get_correlation_id, get_logger
from core.sentry import capture_exception, describe_exception, describe_traceback

logger = get_logger(__name__)

# What a 422 says at most: a body can have hundreds of thousands of errors.
MAX_ERRORS_REPORTED = 25
MAX_ERROR_TEXT = 500

# PostgreSQL's codes (SQLSTATE) for a text it cannot store: longer than its column, with a NUL character, and
# with one inside JSON. It refuses the same request every time.
_REFUSED_TEXTS = frozenset({"22001", "22021", "22P05"})
TEXT_NOT_STORABLE = "A text is too long, or it has a character that cannot be saved."

# Two requests met: one needs a row that the other has just deleted (23503), or each waited for the other (40P01).
_MET_ANOTHER_REQUEST = frozenset({"23503", "40P01"})
# What SQLAlchemy says when refresh() finds no row any more. It has no exception of its own for that.
_ROW_IS_GONE = "Could not refresh instance"
CHANGED_MEANWHILE = "Something this needs was changed or deleted at the same moment. Reload the page and try again."


def _lost_against_another(exc: Exception) -> bool:
    """
    Whether another request has changed or deleted what this one needs. Also after this one's own commit: most
    routes read what they have stored once more before they answer, and a deletion that waited for the commit can
    be quicker.
    """
    if isinstance(exc, (StaleDataError, ObjectDeletedError)):
        return True
    if isinstance(exc, InvalidRequestError):
        return str(exc).startswith(_ROW_IS_GONE)
    return getattr(getattr(exc, "orig", None), "sqlstate", None) in _MET_ANOTHER_REQUEST


def _sendable(value: object) -> str:
    """Short, and encodable: an error's text or place can hold a few characters of the input."""
    return str(value)[:MAX_ERROR_TEXT].encode("utf-8", "replace").decode("utf-8")


async def validation_exception_handler(request: Request, exc: RequestValidationError):
    """
    Handle a request that fails validation: 422 with FastAPI's list under `detail`, in which each error names
    its type, its place and the reason, not the input.

    FIX (2026-12-24, BUG-362): FastAPI's own handler sends the rejected input back with every error. 256 KiB of
    zeros in a list of ids took 9 seconds of computing, during which the process answers nobody else, and
    became an answer of 16 MiB; and input that JSON cannot carry (NaN, Infinity, half of a character pair) made
    the refusal a 500.
    """
    errors: list[dict[str, Any]] = [
        {
            "type": _sendable(error.get("type")),
            "loc": [part if isinstance(part, int) else _sendable(part) for part in error.get("loc", ())],
            "msg": _sendable(error.get("msg")),
        }
        for error in exc.errors()[:MAX_ERRORS_REPORTED]
    ]
    return JSONResponse(status_code=422, content={"detail": errors})


async def http_exception_handler(request: Request, exc: HTTPException):
    """
    Handle HTTP exceptions: {detail, error, status_code, correlation_id}, with the exception's headers.

    FIX (2026-12-11): `detail` is the key FastAPI's own handler answers with, and the one the
    frontend reads (parseErrorMessage in lib/api/client.ts). This body had only `error`, so in
    production every message of the API gave way to a text chosen by the status code: a wrong
    password at sign-in read "Your session has expired". `error` stays, with the same value,
    for the clients that read it. The exception's headers (WWW-Authenticate on a 401) were
    dropped; they are sent now, as FastAPI's handler sends them.
    """
    # Log 5xx errors
    if exc.status_code >= 500:
        logger.error(
            "HTTP error",
            status_code=exc.status_code,
            detail=exc.detail,
            path=request.url.path,
        )

    return JSONResponse(
        status_code=exc.status_code,
        content={
            "detail": exc.detail,
            "error": exc.detail,
            "status_code": exc.status_code,
            "correlation_id": get_correlation_id(),
        },
        headers=getattr(exc, "headers", None),
    )


def _from_the_database(exc: Exception) -> bool:
    """
    Whether the error comes from asyncpg, the database's driver. SQLAlchemy wraps what a statement
    raises, but not what connecting does (BUG-1126): a database that cannot be reached is no
    SQLAlchemyError, but an error of asyncpg or a plain OSError (refused, timed out, unknown host).
    Files and other services raise OSErrors too: what tells them apart is that the traceback of this
    one goes through asyncpg.
    """
    return any(frame.f_globals.get("__name__", "").startswith("asyncpg.") for frame, _ in walk_tb(exc.__traceback__))


async def unhandled_exception_handler(request: Request, exc: Exception):
    """
    Handle unhandled exceptions.
    Logs error, captures in Sentry, and sends alerts for critical errors.
    """
    if _from_the_database(exc):
        return await database_exception_handler(request, exc)

    correlation_id = get_correlation_id()

    # Log the full error
    logger.error(
        "Unhandled exception",
        error=describe_exception(exc),
        error_type=type(exc).__name__,
        path=request.url.path,
        method=request.method,
        traceback=describe_traceback(exc),
    )

    # Capture in Sentry
    capture_exception(exc, path=request.url.path, correlation_id=correlation_id)

    # Send alert for production errors
    if settings.ENVIRONMENT == "production":
        await alert_error(
            title=f"Unhandled Exception: {type(exc).__name__}",
            message=f"Error: {describe_exception(exc)[:200]}",
            fields={
                "Path": request.url.path,
                "Method": request.method,
                "Correlation ID": correlation_id,
            },
        )

    return JSONResponse(
        status_code=500,
        content={
            "error": "Internal server error",
            "correlation_id": correlation_id,
        },
    )


async def database_exception_handler(request: Request, exc: Exception):
    """
    Handle database exceptions with critical alerting.

    FIX (2026-12-29, BUG-1138): a text that no check of ours stopped and the database refuses is no
    outage. It is answered with 422 and reported to Sentry, without an alert. Neither is a request that
    lost against another one (BUG-1059): 409.
    """
    correlation_id = get_correlation_id()

    if getattr(getattr(exc, "orig", None), "sqlstate", None) in _REFUSED_TEXTS:
        logger.warning("The database refused a text", error=describe_exception(exc), path=request.url.path)
        capture_exception(exc, path=request.url.path, correlation_id=correlation_id)
        return JSONResponse(
            status_code=422,
            content={"detail": TEXT_NOT_STORABLE, "error": TEXT_NOT_STORABLE, "correlation_id": correlation_id},
        )

    if _lost_against_another(exc):
        logger.warning("Lost against another request", error=describe_exception(exc), path=request.url.path)
        capture_exception(exc, path=request.url.path, correlation_id=correlation_id)
        return JSONResponse(
            status_code=409,
            content={"detail": CHANGED_MEANWHILE, "error": CHANGED_MEANWHILE, "correlation_id": correlation_id},
        )

    logger.critical(
        "Database error",
        error=describe_exception(exc),
        path=request.url.path,
    )

    capture_exception(exc, path=request.url.path, correlation_id=correlation_id)

    # Database errors are critical
    if settings.ENVIRONMENT == "production":
        await alert_critical(
            title="Database Error",
            message=f"Database operation failed: {describe_exception(exc)[:200]}",
            fields={
                "Path": request.url.path,
                "Correlation ID": correlation_id,
            },
        )

    return JSONResponse(
        status_code=503,
        content={
            "error": "A database error occurred. Please try again later.",
            "correlation_id": correlation_id,
        },
    )
