"""
WebSocket event bridge.

Decouples broadcast helpers from the FastAPI process holding WS connections.
Producers (Celery workers, route handlers, anywhere) call publish().
The FastAPI process runs subscribe_loop() as a background task; it receives
envelopes from Redis and dispatches to the ConnectionManager.

Why this exists: ConnectionManager holds WS connections in an in-process
dict. A Celery worker calling manager.broadcast(...) directly hits a
different process's empty manager — the message never reaches the client.
Redis pub/sub crosses the process boundary.

Envelope schema:
    {
        "method": "broadcast" | "broadcast_sentiment",
        "kwargs": {
            # for "broadcast":          channel, message, user_id
            # for "broadcast_sentiment": product_id, message, user_id
        }
    }
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID

import redis.asyncio as aioredis

from core.config import settings

logger = logging.getLogger(__name__)

WS_CHANNEL = "ws:events"

# How long a publish may wait for Redis to accept the connection, then to answer. Without
# a bound a Redis that stopped answering held the publishing request or task forever.
PUBLISH_SOCKET_TIMEOUT_SECONDS = 5.0

# After how long without a message the subscriber sends a PING, and how long it waits for that
# answer (and for any other one) before it connects again. A Redis whose host moves or crashes
# closes no connection: a subscriber that only listens then hears nothing any more, without an
# error, and no open dashboard has a live update until the API is started again (BUG-1125).
SUBSCRIBE_QUIET_SECONDS = 30.0
SUBSCRIBE_ANSWER_SECONDS = 15.0

# The publish client, made on first use, and the event loop it was made on. A Redis
# connection belongs to the loop that opened it. Until 2026-12-10 one client served the
# whole process while Celery task modules ran each task on a loop of their own and
# closed it afterwards, so the first publish of each later task went through a
# connection of a closed loop and failed. A publish on another loop than the client's
# makes a client for that loop (there is no await between the check and the assignment,
# so two publishes on one loop cannot both make one). The API process has one loop, and
# since 2026-12-10 so has each worker process (workers/event_loop.py): one client each.
# A client is closed with close_publish_client(), on its own loop, before that loop is
# closed; workers/event_loop.py does so when it gives up a loop.
_publish_client: aioredis.Redis | None = None
_publish_client_loop: asyncio.AbstractEventLoop | None = None


async def _get_publish_client() -> aioredis.Redis:
    global _publish_client, _publish_client_loop
    loop = asyncio.get_running_loop()
    if _publish_client is None or _publish_client_loop is not loop:
        _publish_client = aioredis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=PUBLISH_SOCKET_TIMEOUT_SECONDS,
            socket_timeout=PUBLISH_SOCKET_TIMEOUT_SECONDS,
        )
        _publish_client_loop = loop
    return _publish_client


def publish_client_loop() -> asyncio.AbstractEventLoop | None:
    """The event loop the publish client was made on; None while there is no client."""
    return _publish_client_loop


async def close_publish_client() -> None:
    """
    Close the publish client and its Redis connection, if it was made on the running loop
    (a connection can only be closed on its own loop: a client of another loop is left
    alone). The next publish makes a new client. Never raises.
    """
    global _publish_client, _publish_client_loop
    if _publish_client is None or _publish_client_loop is not asyncio.get_running_loop():
        return
    client, _publish_client, _publish_client_loop = _publish_client, None, None
    try:
        await client.aclose()
    except Exception as e:
        logger.warning("ws_bridge: closing the publish client failed: %s", type(e).__name__)


def _json_value(value: object) -> object:
    """
    json.dumps' fallback for the values event data is made of: a Decimal (a price, a score)
    as a number, a UUID as its text, a date or datetime in ISO format, an enum as its value.
    Anything else raises TypeError, as json.dumps would.
    """
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Enum):
        return value.value
    raise TypeError(f"{type(value).__name__} is not JSON serializable")


async def publish(envelope: dict[str, Any]) -> None:
    """
    Publish a WS event envelope to Redis. Safe to call from any process.
    Raises on Redis failure — callers decide whether to swallow.

    Event data may hold Decimal, UUID, date/datetime and enum values (_json_value): before
    2026-12-10 json.dumps raised on a Decimal, and the best-effort callers swallowed it.
    """
    client = await _get_publish_client()
    payload = json.dumps(envelope, default=_json_value)
    await client.publish(WS_CHANNEL, payload)


async def _dispatch(envelope: dict[str, Any]) -> None:
    """Dispatch a received envelope to the appropriate manager method."""
    # Deferred import: avoids circular dependency with core.websocket
    from core.websocket import manager

    method = envelope.get("method")
    kwargs = envelope.get("kwargs", {})

    try:
        if method == "broadcast":
            await manager.broadcast(**kwargs)
        elif method == "broadcast_sentiment":
            await manager.broadcast_sentiment(**kwargs)
        else:
            logger.warning("ws_bridge: unknown method %r in envelope", method)
    except TypeError:
        logger.exception("ws_bridge: bad kwargs for method=%s", method)
    except Exception:
        logger.exception("ws_bridge: dispatch failed for method=%s", method)


async def _safe_close(pubsub, client) -> None:
    # Without an UNSUBSCRIBE: Redis ends the subscription with the connection. To send one after the
    # connection is lost, redis-py would open another one, and could wait there for ever (BUG-1125).
    if pubsub is not None:
        with contextlib.suppress(Exception):
            await pubsub.close()
    if client is not None:
        with contextlib.suppress(Exception):
            await client.close()


async def _next_message(pubsub) -> dict[str, Any]:
    """
    The next message of the subscription, or the answer to the PING that a quiet one is tested
    with. Raises TimeoutError when Redis does not answer.

    redis-py cannot tell a quiet subscription from a dead one: with health_check_interval it
    sends PINGs, but does not miss an answer, and with socket_timeout listen() ends on both.
    """
    # Around everything: when Redis closes the connection, get_message() opens another one first, and
    # its own timeout does not count there.
    async with asyncio.timeout(SUBSCRIBE_QUIET_SECONDS + SUBSCRIBE_ANSWER_SECONDS):
        message = await pubsub.get_message(timeout=SUBSCRIBE_QUIET_SECONDS)
        if message is None:
            await pubsub.ping()
            message = await pubsub.get_message(timeout=None)
        return message


async def subscribe_loop() -> None:
    """
    Long-running subscriber. Run as a FastAPI background task via lifespan.
    Reconnects on Redis errors, and when Redis does not answer any more, with exponential
    backoff. Cancellable.
    """
    backoff = 1.0
    max_backoff = 30.0

    while True:
        client = None
        pubsub = None
        try:
            # Without socket_timeout: redis-py then sends through asyncio.wait_for(), which up to Python 3.11
            # can lose the cancellation that ends this loop, and main.py waits for that end.
            client = aioredis.from_url(
                settings.REDIS_URL, decode_responses=True, socket_connect_timeout=SUBSCRIBE_ANSWER_SECONDS
            )
            pubsub = client.pubsub()
            async with asyncio.timeout(SUBSCRIBE_ANSWER_SECONDS):
                await pubsub.subscribe(WS_CHANNEL)
            logger.info("ws_bridge: subscribed to %s", WS_CHANNEL)
            backoff = 1.0  # reset after successful connect

            while True:
                message = await _next_message(pubsub)
                if message.get("type") != "message":
                    continue
                try:
                    envelope = json.loads(message["data"])
                except (json.JSONDecodeError, TypeError):
                    logger.warning("ws_bridge: invalid JSON in payload")
                    continue
                await _dispatch(envelope)

        except asyncio.CancelledError:
            logger.info("ws_bridge: subscribe_loop cancelled, shutting down")
            await _safe_close(pubsub, client)
            raise

        except Exception:
            logger.exception("ws_bridge: subscribe_loop error, reconnecting in %.1fs", backoff)
            await _safe_close(pubsub, client)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, max_backoff)
