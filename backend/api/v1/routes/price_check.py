"""
Price Check SSE endpoint — public, unauthenticated, rate-limited.

GET /api/v1/audit/price-check/stream?store_url=...&email=...&category=...

Streams Server-Sent Events as the Scout → Analyst → Strategist pipeline
runs. Each event is a JSON object with {agent, status, message, data}.

The final event has agent="complete" and data=full PriceCheckReport.

SECURITY (2026-12-01), with the store scan behind core.safe_fetch
(services/audit/store_scanner.py):
  * the rate limit is kept per client as core.rate_limit.get_client_ip() finds it (behind
    the proxy, request.client.host is the proxy's address, so every visitor shared one
    bucket of 10 an hour), an IPv6 client per /64 (services/audit/client_address.py);
  * audit_requests.ip_hash holds a keyed hash (HMAC-SHA256) of that address: it held the
    raw address;
  * store_url and email are bounded by their column sizes, category and the store name
    (made from the host) cut to their own;
  * the stream carries fixed messages only, and nothing the caller typed reaches a log
    line raw (quoted with %r; the email is not logged).

FIX (2026-12-23, BUG-713): the Redis client that counts the requests has a read timeout, and a
Redis that failed is not asked again for REDIS_RETRY_SECONDS. One that took the connection and
never answered held the event loop, and so the whole API process, for good. A count and its
expiry are one transaction: a count that is not answered in time can still have been made, and
one without an expiry refuses its client for good once it has reached ten.
"""

from __future__ import annotations

import contextlib
import json
import logging
import time
from datetime import UTC, datetime

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import text

from core.rate_limit import REDIS_RETRY_SECONDS, REDIS_TIMEOUT_SECONDS, get_client_ip
from db.session import get_session
from services.audit.audit_orchestrator import run_price_check
from services.audit.client_address import address_hash, client_key

logger = logging.getLogger(__name__)

# The sizes of the audit_requests columns these values are stored in
# (alembic/versions/price_check_001_create_audit_requests.py). A longer store URL or email
# is refused: stored, it would fail the insert, and the lead with it.
MAX_STORE_URL_LENGTH = 500
MAX_EMAIL_LENGTH = 255
MAX_CATEGORY_LENGTH = 100  # optional and only a hint: cut to fit
# Made from the store's host, and title case lengthens some letters ("ΐ" is three
# characters in title case): a valid host of 253 characters can give a longer name. Cut to
# fit, or the UPDATE fails and the lead keeps no report.
MAX_STORE_NAME_LENGTH = 255
UNEXPECTED_ERROR = "An unexpected error occurred. Please try again."

router = APIRouter(prefix="/audit", tags=["price-check"])

# ── CORS allowlist ────────────────────────────────────────────────────

AUDIT_ALLOWED_ORIGINS = {
    "https://getactualprice.com",
    "https://www.getactualprice.com",
    "https://ssp-staging.vercel.app",
    "https://ssp-staging-f3zwnp7el-msakou-bcitcas-projects.vercel.app",
    "http://localhost:4321",  # Astro dev
    "http://localhost:3000",  # Next.js dev
}


def _cors_origin(request: Request) -> str:
    """
    Return the correct Access-Control-Allow-Origin value.
    If the request origin is in the allowlist, echo it back.
    Otherwise return the primary production origin.
    """
    origin = request.headers.get("origin", "")
    if origin in AUDIT_ALLOWED_ORIGINS:
        return origin
    return "https://getactualprice.com"


# ── Distributed rate limiter (Redis-backed) ──────────────────────────

RATE_LIMIT_MAX = 10  # max requests
RATE_LIMIT_WINDOW = 3600  # per hour (seconds)

_redis_client = None
_redis_retry_at = 0.0  # on time.monotonic()'s clock


def _get_redis():
    """The Redis client that counts the requests, made on first use; None while Redis is not asked."""
    global _redis_client
    if _redis_client is None and time.monotonic() >= _redis_retry_at:
        import redis

        from core.config import settings

        try:
            client = redis.from_url(
                settings.REDIS_URL,
                socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
                socket_timeout=REDIS_TIMEOUT_SECONDS,
                decode_responses=True,
            )
            client.ping()
            _redis_client = client
        except Exception:
            logger.warning("Redis unavailable for rate limiting, falling back to in-memory")
            _leave_redis()
    return _redis_client


def _leave_redis() -> None:
    """Close the client, and count in memory until REDIS_RETRY_SECONDS from now."""
    global _redis_client, _redis_retry_at
    if _redis_client is not None:
        _redis_client.close()
        _redis_client = None
    _redis_retry_at = time.monotonic() + REDIS_RETRY_SECONDS


# In-memory fallback (single-process only, used when Redis is unavailable)
_rate_limit_store: dict[str, list[float]] = {}
# Clients the fallback keeps at most: one entry per client seen within the window, and
# a client that is not seen again is forgotten once the store is full.
MAX_TRACKED_CLIENTS = 10_000


def _forget_idle_clients(window_start: float) -> None:
    """Make room in the full fallback store: drop the clients idle for the whole window, then the oldest."""
    for client in [c for c, times in _rate_limit_store.items() if not times or times[-1] <= window_start]:
        del _rate_limit_store[client]
    excess = len(_rate_limit_store) - MAX_TRACKED_CLIENTS * 9 // 10
    for client in list(_rate_limit_store)[: max(excess, 0)]:  # insertion order: the oldest first
        del _rate_limit_store[client]


def _check_rate_limit(client: str) -> bool:
    """
    Return True if the request is allowed, False if rate-limited.

    `client` is the client's key (client_address.client_key): a hash, so no address is
    kept in Redis or in memory.
    """
    r = _get_redis()
    if r is not None:
        try:
            key = f"price_check_rl:{client}"
            with r.pipeline() as transaction:
                transaction.set(key, 0, ex=RATE_LIMIT_WINDOW, nx=True)
                transaction.incr(key)
                current = transaction.execute()[1]
            return current <= RATE_LIMIT_MAX
        except Exception:
            logger.warning("Redis rate limit check failed, falling back to in-memory")
            _leave_redis()

    # Fallback: in-memory (per-process, best-effort)
    now = time.time()
    window_start = now - RATE_LIMIT_WINDOW

    if client not in _rate_limit_store:
        if len(_rate_limit_store) >= MAX_TRACKED_CLIENTS:
            _forget_idle_clients(window_start)
        _rate_limit_store[client] = []

    _rate_limit_store[client] = [t for t in _rate_limit_store[client] if t > window_start]

    if len(_rate_limit_store[client]) >= RATE_LIMIT_MAX:
        return False

    _rate_limit_store[client].append(now)
    return True


# ── Lead storage ──────────────────────────────────────────────────────


async def _store_lead(
    email: str,
    store_url: str,
    store_name: str = "",
    category: str | None = None,
    ip_hash: str | None = None,
) -> None:
    """
    Store the Price Check lead in the audit_requests table.
    Best-effort — failures are logged but don't break the scan.
    """
    try:
        async for db in get_session():
            await db.execute(
                text(
                    """
                    INSERT INTO audit_requests
                        (email, store_url, store_name, category, ip_hash, created_at)
                    VALUES
                        (:email, :store_url, :store_name, :category, :ip_hash, :now)
                    """
                ),
                {
                    "email": email,
                    "store_url": store_url,
                    "store_name": store_name,
                    "category": category,
                    "ip_hash": ip_hash,
                    "now": datetime.now(UTC),
                },
            )
            await db.commit()
            logger.info("Stored price check lead for %r", store_url[:100])
    except Exception as e:
        # The type only: a database error's text repeats the statement's parameters (the email).
        logger.warning("Failed to store a price check lead: %s", type(e).__name__)


async def _update_lead_report(
    email: str,
    store_url: str,
    report: dict,
) -> None:
    """
    Update the audit_requests row with the completed report data.
    Best-effort — failures are logged but don't break anything.
    """
    try:
        async for db in get_session():
            await db.execute(
                text(
                    """
                    UPDATE audit_requests
                    SET
                        store_name               = :store_name,
                        products_scanned         = :products_scanned,
                        competitors_found        = :competitors_found,
                        estimated_monthly_impact = :monthly_impact,
                        estimated_annual_impact  = :annual_impact,
                        confidence               = :confidence,
                        report_data              = :report_data
                    WHERE email = :email
                      AND store_url = :store_url
                      AND report_data IS NULL
                    """
                ),
                {
                    "store_name": str(report.get("store_name") or "")[:MAX_STORE_NAME_LENGTH],
                    "products_scanned": report.get("products_scanned"),
                    "competitors_found": report.get("competitors_found"),
                    "monthly_impact": report.get("estimated_monthly_impact"),
                    "annual_impact": report.get("estimated_annual_impact"),
                    "confidence": report.get("confidence"),
                    "report_data": json.dumps(report),
                    "email": email,
                    "store_url": store_url,
                },
            )
            await db.commit()
            logger.info("Updated price check report for %r", store_url[:100])
    except Exception as e:
        logger.warning("Failed to update a price check lead's report: %s", type(e).__name__)


# ── SSE streaming endpoint ────────────────────────────────────────────


def _error_event(message: str) -> str:
    event = {"agent": "error", "status": "error", "message": message, "data": None}
    return f"data: {json.dumps(event)}\n\n"


def _single_error(message: str, headers: dict[str, str]) -> StreamingResponse:
    """A stream of one error event (a fixed message)."""

    async def stream():
        yield _error_event(message)

    return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)


@router.get("/price-check/stream")
async def price_check_stream(
    request: Request,
    store_url: str = Query(..., description="Shopify or WooCommerce store URL"),
    email: str = Query(..., description="Lead capture email"),
    category: str | None = Query(None, description="Optional product category"),
):
    """
    Stream a Price Check scan via Server-Sent Events.
    The frontend connects with EventSource and receives JSON events
    as each agent completes its work.
    """
    allowed_origin = _cors_origin(request)

    sse_headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
        "Access-Control-Allow-Origin": allowed_origin,
        "Vary": "Origin",
    }

    # Rate limiting, per client (an IPv6 client per /64), keyed by a hash of its address
    client_address = get_client_ip(request)
    if not _check_rate_limit(client_key(client_address)):
        return _single_error("Rate limit exceeded. Please try again in an hour.", sse_headers)

    # Input validation
    store_url = store_url.strip() if store_url else ""
    email = email.strip() if email else ""
    category = category.strip()[:MAX_CATEGORY_LENGTH] if category else None

    if not store_url:
        return _single_error("Store URL is required.", sse_headers)
    if len(store_url) > MAX_STORE_URL_LENGTH:
        return _single_error("Store URL is too long.", sse_headers)

    if not email:
        return _single_error("Email is required.", sse_headers)
    if len(email) > MAX_EMAIL_LENGTH:
        return _single_error("Email is too long.", sse_headers)

    # Store lead on scan start (best-effort)
    with contextlib.suppress(Exception):
        await _store_lead(
            email=email,
            store_url=store_url,
            category=category,
            ip_hash=address_hash(client_address),
        )

    # Stream the pipeline
    async def event_stream():
        try:
            async for event in run_price_check(
                store_url=store_url,
                email=email,
                category=category,
            ):
                if await request.is_disconnected():
                    logger.info("Client disconnected during price check")
                    return

                # On completion, backfill full report data
                if event.get("agent") == "complete" and event.get("status") == "done" and event.get("data"):
                    with contextlib.suppress(Exception):
                        await _update_lead_report(
                            email=email,
                            store_url=store_url,
                            report=event["data"],
                        )

                yield f"data: {json.dumps(event)}\n\n"

        except Exception as e:
            # A fixed message, and the type in the log: the exception's text may come from the
            # store or the caller.
            logger.error("Price check stream error: %s", type(e).__name__)
            yield _error_event(UNEXPECTED_ERROR)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers=sse_headers,
    )
