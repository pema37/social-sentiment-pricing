# backend/core/sentry.py
"""
Sentry error tracking and performance monitoring.

FIX (2026-12-10): tokens in the request's query string and URL are redacted before an
event or a transaction is sent (_scrub_request_tokens). The WebSocket endpoints take the
JWT as ?token=..., and the SDK reports a request's query string as it came.
"""

import sentry_sdk
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.redis import RedisIntegration
from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration

from core.config import settings
from core.logging import REDACTED, get_logger, redact_tokens

logger = get_logger(__name__)


def configure_sentry() -> None:
    """Initialize Sentry SDK if DSN is configured."""

    if not settings.SENTRY_DSN:
        logger.info("Sentry DSN not configured, skipping initialization")
        return

    try:
        sentry_sdk.init(
            dsn=settings.SENTRY_DSN,
            environment=settings.ENVIRONMENT,
            release=f"{settings.APP_NAME}@{settings.APP_VERSION}",
            # Performance monitoring
            traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
            profiles_sample_rate=settings.SENTRY_PROFILES_SAMPLE_RATE,
            # Integrations
            integrations=[
                FastApiIntegration(transaction_style="endpoint"),
                SqlalchemyIntegration(),
                RedisIntegration(),
                CeleryIntegration(),
                LoggingIntegration(
                    level=None,  # Capture all levels
                    event_level=40,  # Only send ERROR and above to Sentry
                ),
            ],
            # Data scrubbing
            send_default_pii=False,
            # Filter out health checks and static files
            before_send=_before_send,
            before_send_transaction=_before_send_transaction,
        )
    except Exception as e:
        logger.warning(f"Sentry initialization failed: {e}")
        return

    logger.info(
        "Sentry initialized",
        environment=settings.ENVIRONMENT,
        traces_sample_rate=settings.SENTRY_TRACES_SAMPLE_RATE,
    )


def _before_send(event, hint):
    """Filter events before sending to Sentry."""
    # Skip certain exceptions
    if "exc_info" in hint:
        exc_type, exc_value, _ = hint["exc_info"]

        # Skip 404s and validation errors
        if (
            exc_type.__name__ in ("HTTPException",)
            and hasattr(exc_value, "status_code")
            and exc_value.status_code in (404, 422)
        ):
            return None

    _scrub_request_tokens(event)
    return event


def _before_send_transaction(event, hint):
    """Filter transactions before sending to Sentry."""
    # Skip health check endpoints
    transaction_name = event.get("transaction", "")
    if any(path in transaction_name for path in ["/health", "/ready", "/live"]):
        return None

    _scrub_request_tokens(event)
    return event


def _scrub_request_tokens(event) -> None:
    """
    Redact tokens (token=..., access_token=...) in the event's request query string and URL,
    in place. The SDK sends the query string as text; a dict or a list of pairs, which the
    event format allows as well, has the values of its token parameters redacted.
    """
    request = event.get("request") if isinstance(event, dict) else None
    if not isinstance(request, dict):
        return

    query = request.get("query_string")
    if isinstance(query, bytes):
        query = query.decode("latin-1")
    if isinstance(query, str):
        request["query_string"] = redact_tokens(query)
    elif isinstance(query, dict):
        request["query_string"] = {
            name: REDACTED if "token" in str(name).lower() else value for name, value in query.items()
        }
    elif isinstance(query, list):
        request["query_string"] = [
            [pair[0], REDACTED]
            if isinstance(pair, list | tuple) and len(pair) == 2 and "token" in str(pair[0]).lower()
            else pair
            for pair in query
        ]

    url = request.get("url")
    if isinstance(url, str):
        request["url"] = redact_tokens(url)


def capture_exception(error: Exception, **context) -> None:
    """Capture an exception with additional context."""
    with sentry_sdk.push_scope() as scope:
        for key, value in context.items():
            scope.set_extra(key, value)
        sentry_sdk.capture_exception(error)


def capture_message(message: str, level: str = "info", **context) -> None:
    """Capture a message with additional context."""
    with sentry_sdk.push_scope() as scope:
        for key, value in context.items():
            scope.set_extra(key, value)
        sentry_sdk.capture_message(message, level=level)


def set_user(user_id: str, email: str | None = None, username: str | None = None) -> None:
    """Set user context for Sentry."""
    sentry_sdk.set_user(
        {
            "id": user_id,
            "email": email,
            "username": username,
        }
    )
