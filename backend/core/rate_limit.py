# backend/core/rate_limit.py
"""
Rate limiting configuration for API endpoints.
Uses slowapi with Redis backend for distributed rate limiting.

FIX (2026-01-24): Added explicit type annotations for Limiter to fix Pylance warnings.
FIX (2026-03-29): AP-033 — Close Redis test connection after ping.
Previously the test Redis client `r` was created, pinged, and then abandoned
without calling r.close(). Each app startup leaked one connection from the
connection pool. Fixed: call r.close() in a finally block after the ping.
NEW (2026-12-11, BUG-352): reset_mail_quota_ok, at most three password-reset e-mails an
hour per address, counted in the limiter's storage under a keyed hash of the address.
"""

import hashlib
import hmac
import logging
from collections.abc import Callable
from typing import Any, TypeVar, cast

from fastapi import Request
from fastapi.responses import JSONResponse
from limits import parse as parse_limit
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from core.config import settings

logger = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])


def get_client_ip(request: Request) -> str:
    """
    Get client IP address, handling proxies securely.

    Uses the rightmost IP in X-Forwarded-For (appended by the nearest
    trusted proxy, e.g. Railway) rather than the leftmost (which the
    client can spoof). Falls back to the direct connection IP.

    FIXED (2026-12-01): every X-Forwarded-For field is read, in order, as one list (RFC
    9110: fields of the same name are one comma-separated list). Only the first field was
    read: a client that sent its own field ahead of the one the proxy adds chose the key
    of every rate limit.
    """
    entries = [ip.strip() for field in request.headers.getlist("X-Forwarded-For") for ip in field.split(",")]
    entries = [ip for ip in entries if ip]
    if entries:
        return entries[-1]
    return get_remote_address(request)


def _create_limiter() -> Limiter:
    """
    Create rate limiter with Redis if available, otherwise memory.
    Tests the Redis connection before using it.
    """
    redis_url = settings.REDIS_URL

    if redis_url and "localhost" not in redis_url and "127.0.0.1" not in redis_url:
        try:
            import redis

            # AP-033: Use a context variable so we can close it in finally.
            r = redis.from_url(redis_url, socket_connect_timeout=2)
            try:
                r.ping()
            finally:
                # AP-033: Always close the test connection — previously leaked.
                # Without this, each app restart consumed one connection from
                # the pool and never returned it.
                r.close()

            logger.info("Rate limiter initialized with Redis backend")
            return Limiter(
                key_func=get_client_ip,
                storage_uri=redis_url,
                strategy="fixed-window",
                default_limits=["100/minute"],
            )
        except Exception as e:
            logger.warning(
                "Redis connection failed for rate limiter, falling back to in-memory storage. "
                "Rate limiting will not be shared across workers. Error: %s",
                e,
            )

    logger.warning("Rate limiter initialized with in-memory backend — rate limits are per-worker and reset on restart")
    return Limiter(
        key_func=get_client_ip,
        storage_uri="memory://",
        strategy="fixed-window",
        default_limits=["100/minute"],
    )


limiter: Limiter = _create_limiter()


def rate_limit(limit_string: str) -> Callable[[F], F]:
    """
    Typed rate limit decorator.

    Usage:
        @rate_limit(WRITE_RATE_LIMIT)
        async def my_endpoint(request: Request, ...):
            ...
    """

    def decorator(func: F) -> F:
        return cast("F", limiter.limit(limit_string)(func))

    return decorator


def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """Custom handler for rate limit exceeded errors."""
    return JSONResponse(
        status_code=429,
        content={"detail": "Too many requests. Please try again later."},
        headers={"Retry-After": "60"},
    )


# ───────────────────── Rate Limit Tiers ───────────────────── #

AUTH_RATE_LIMIT: str = "5/minute"
REGISTER_RATE_LIMIT: str = "3/minute"
PASSWORD_RESET_RATE_LIMIT: str = "3/minute"
# Per address, not per client: see reset_mail_quota_ok.
PASSWORD_RESET_MAIL_LIMIT: str = "3/hour"

WRITE_RATE_LIMIT: str = "30/minute"
BULK_RATE_LIMIT: str = "10/minute"

READ_RATE_LIMIT: str = "100/minute"

ANALYSIS_RATE_LIMIT: str = "20/minute"
EXPORT_RATE_LIMIT: str = "5/minute"

WEBHOOK_RATE_LIMIT: str = "200/minute"


# ───────────────────── Password-reset e-mails per address ───────────────────── #

# The namespace of the quota's counters in the limiter's storage, apart from the IP limits.
_RESET_MAIL_SCOPE = "pwreset-mail"


def reset_mail_quota_ok(email: str) -> bool:
    """
    Count one password-reset e-mail for `email` (lower-cased by the caller) and say whether it
    is within PASSWORD_RESET_MAIL_LIMIT: three an hour per address, whichever clients ask. The
    IP limit of POST /auth/forgot-password alone would let a caller with many addresses flood
    one inbox.

    The counter lives in the limiter's storage (Redis when it is reachable, so shared by every
    worker), under an HMAC-SHA256 of the address keyed with the JWT secret: never the address
    itself, and not a plain hash that a list of addresses could be matched against.

    Fails closed: when the counter cannot be read or written, False (no e-mail; the route's
    answer is the same). The warning names the exception's class only: the message of a
    storage error may hold its URL, password included.
    """
    try:
        key = hmac.new(
            settings.JWT_SECRET_KEY.encode(),
            b"password-reset-mail\x00" + email.encode(),
            hashlib.sha256,
        ).hexdigest()[:32]
        return bool(limiter.limiter.hit(parse_limit(PASSWORD_RESET_MAIL_LIMIT), _RESET_MAIL_SCOPE, key))
    except Exception as exc:
        logger.warning("Password reset e-mail quota could not be checked (%s): no e-mail is sent", type(exc).__name__)
        return False
