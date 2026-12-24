# backend/core/ws_tickets.py

"""
One-time tickets for WebSocket handshakes.

NEW (2026-12-15, BUG-372). A browser cannot set a header on a WebSocket handshake, so the
frontend put the access JWT in the handshake URL (?token=<jwt>): a credential that calls the
whole API for 60 minutes, in the URL that uvicorn's handshake line, the proxies on the way and
the browser's own tools record. A ticket takes its place there. POST /api/v1/ws/ticket, signed
in like every other API call, answers a random ticket (issue), and the handshake presents it
as ?ticket=<ticket> (redeem; api/v1/routes/websockets.py has both sides).

What a ticket is worth to whoever reads it in a log:
  * it opens one socket: redeem() takes it out of the store in the step that reads it (MULTI,
    GET, DEL, EXEC), so of two handshakes with one ticket only one finds it;
  * for TICKET_TTL_SECONDS from its issue;
  * from the Origin that asked for it (the claims carry it; the handshake compares);
  * and it is not the session: it calls nothing.

The store is Redis (settings.REDIS_URL), so the POST and the handshake may reach different API
processes. A ticket is kept under its SHA-256, never as it is: a copy of the store (a dump, a
backup, MONITOR) opens nothing.

When Redis cannot be asked within STORE_CALL_TIMEOUT_SECONDS, or fails in any way: fail closed.
issue() raises TicketStoreError (the route answers 503) and redeem() answers None (the
handshake is refused). No live update is lost by that: every event a socket carries comes
through Redis as well (core/ws_bridge.py).

Nothing here logs a ticket, its key, its claims, or the text of a Redis error (which may name
the Redis host).
"""

import asyncio
import hashlib
import json
import logging
import re
import secrets
from dataclasses import dataclass

import redis.asyncio as aioredis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from core.config import settings

logger = logging.getLogger(__name__)

# How long a ticket opens a socket: the time between the frontend's POST and its handshake.
TICKET_TTL_SECONDS = 30

# How long Redis may take to accept a connection, then to answer one command.
STORE_TIMEOUT_SECONDS = 1.0
# How long one question to the store may take in all (a connection, a command, one retry).
STORE_CALL_TIMEOUT_SECONDS = 2.0

_KEY_PREFIX = "ws:ticket:"
# 256 random bits as URL-safe text: what secrets.token_urlsafe(_TICKET_BYTES) answers.
_TICKET_BYTES = 32
_TICKET_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")


class TicketStoreError(Exception):
    """
    A ticket could not be stored: Redis is down, too slow or refused. The text is the class of
    the failure only (the failure's own text may name the Redis host).
    """


@dataclass(frozen=True)
class TicketClaims:
    """Who a ticket was issued to: the account, and the Origin of the request that asked for it."""

    user_id: str
    # None: the request carried no Origin header (a client that is not a browser).
    origin: str | None


# The Redis client, made on first use, and the event loop it was made on: a connection belongs
# to the loop that opened it, so a call on another loop makes a client of its own (as
# core/ws_bridge.py and core/token_revocation.py do). The API process runs one loop: one client.
_client: aioredis.Redis | None = None
_client_loop: asyncio.AbstractEventLoop | None = None


def _get_client() -> aioredis.Redis:
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client_loop is not loop:
        _client = aioredis.from_url(
            settings.REDIS_URL,
            socket_connect_timeout=STORE_TIMEOUT_SECONDS,
            socket_timeout=STORE_TIMEOUT_SECONDS,
            # One immediate retry (a pooled connection that Redis has closed), not redis-py's
            # default of three with backoff, which would hold a handshake for seconds.
            retry=Retry(NoBackoff(), 1),
        )
        _client_loop = loop
    return _client


def _key(ticket: str) -> str:
    return _KEY_PREFIX + hashlib.sha256(ticket.encode()).hexdigest()


async def issue(user_id: str, origin: str | None) -> str:
    """
    A new ticket for `user_id`, bound to `origin` (the Origin header of the request that asks
    for it; None when it carried none), good for one redeem() within TICKET_TTL_SECONDS.

    Raises TicketStoreError when the ticket could not be stored: it is then not handed out.
    """
    ticket = secrets.token_urlsafe(_TICKET_BYTES)
    claims = json.dumps({"sub": user_id, "origin": origin})
    try:
        async with asyncio.timeout(STORE_CALL_TIMEOUT_SECONDS):
            stored = await _get_client().set(_key(ticket), claims, ex=TICKET_TTL_SECONDS, nx=True)
    except Exception as exc:
        raise TicketStoreError(type(exc).__name__) from exc
    if not stored:
        # NX: the key was there. Two tickets are never the same text (256 random bits), so this
        # is a SET that Redis took and whose answer was lost before the retry. Either way the
        # claims under that key are not known to be these: the ticket is not handed out.
        raise TicketStoreError("NotStored")
    return ticket


async def redeem(ticket: str) -> TicketClaims | None:
    """
    Take the ticket out of the store and answer its claims; None when there is no such ticket
    (never issued, expired, redeemed before) and when the store cannot be asked. Whatever is
    answered, the ticket is gone afterwards: it opens one socket at most.

    A text that cannot be a ticket is refused without asking Redis.
    """
    if not _TICKET_FORMAT.fullmatch(ticket):
        return None
    key = _key(ticket)
    try:
        async with asyncio.timeout(STORE_CALL_TIMEOUT_SECONDS):
            # MULTI, GET, DEL, EXEC: read and deleted in one step, so that two handshakes with
            # one ticket cannot both read it (GETDEL would do, but needs Redis 6.2).
            async with _get_client().pipeline(transaction=True) as transaction:
                transaction.get(key)
                transaction.delete(key)
                stored, _deleted = await transaction.execute()
    except Exception as exc:
        logger.warning("A WebSocket ticket was refused: the ticket store could not be asked (%s)", type(exc).__name__)
        return None
    if stored is None:
        return None
    return _claims_of(stored)


def _claims_of(stored: str | bytes) -> TicketClaims | None:
    """The claims issue() stored; None (and a warning) for a value that is not one of them."""
    try:
        claims = json.loads(stored)
    except (TypeError, ValueError):
        claims = None
    user_id = claims.get("sub") if isinstance(claims, dict) else None
    origin = claims.get("origin") if isinstance(claims, dict) else None
    if not isinstance(user_id, str) or not user_id or not (origin is None or isinstance(origin, str)):
        logger.warning("A WebSocket ticket was refused: its stored claims cannot be read")
        return None
    return TicketClaims(user_id=user_id, origin=origin)
