"""
The circuit breaker of core.websocket's broadcast helpers (fixed 2026-12-10).

After a publish that timed out or could not reach Redis, the publishes of the next
PUBLISH_PAUSE_SECONDS on that event loop are skipped, with a debug log. Before, every
publish waited out the timeout again, so a batch that sends one event per item paid it once
per item. What trips it:

  * the helper's own timeout (PUBLISH_TIMEOUT_SECONDS), a Redis TimeoutError or a Redis
    ConnectionError, however long they took;
  * any other failure, the cancellation by a caller's own cap included, once the publish
    had waited PUBLISH_STALLED_SECONDS. A failure that came at once costs nothing and
    pauses nothing, and neither does a cancellation of a publish that had only just started.

core.ws_bridge.publish is replaced: nothing leaves the process.
"""

import asyncio
import importlib
import logging
from unittest.mock import patch

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

pytestmark = pytest.mark.timeout(30)

ENVELOPE = {"method": "broadcast", "kwargs": {"channel": "prices", "message": {"type": "price_update"}, "user_id": "u"}}


@pytest.fixture
def websocket(monkeypatch):
    """core.websocket with its breaker closed, and short waits."""
    module = importlib.import_module("core.websocket")
    # raising=False: run against a core.websocket without the breaker, these tests fail on
    # what they check, not on the setup.
    monkeypatch.setattr(module, "_paused_loop", None, raising=False)
    monkeypatch.setattr(module, "_paused_until", 0.0, raising=False)
    monkeypatch.setattr(module, "PUBLISH_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(module, "PUBLISH_STALLED_SECONDS", 0.1, raising=False)
    return module


@pytest.fixture
def patient_websocket(websocket, monkeypatch):
    """The same, where only a failure after a whole second counts as a stall: what a test
    expects to pause nothing does not depend on how busy the machine is."""
    monkeypatch.setattr(websocket, "PUBLISH_STALLED_SECONDS", 1.0, raising=False)
    return websocket


def redis_that(*, raises=None, hangs=False):
    """A core.ws_bridge.publish that records its calls and fails (raises / hangs) or succeeds."""
    calls = []

    async def publish(envelope):
        calls.append(envelope)
        if hangs:
            await asyncio.Event().wait()
        if raises is not None:
            raise raises

    return calls, patch("core.ws_bridge.publish", publish)


async def publish_twice(websocket):
    await websocket._publish_best_effort(ENVELOPE)
    await websocket._publish_best_effort(ENVELOPE)


async def test_a_publish_that_times_out_pauses_the_next_ones(websocket, caplog):
    calls, redis = redis_that(hangs=True)

    with redis, caplog.at_level(logging.DEBUG, logger="core.websocket"):
        await publish_twice(websocket)

    assert len(calls) == 1
    assert any(
        record.levelno == logging.DEBUG and "broadcast skipped" in record.getMessage() for record in caplog.records
    )
    assert [record.levelno for record in caplog.records if "are skipped for the next" in record.getMessage()] == [
        logging.WARNING
    ]


@pytest.mark.parametrize(
    "error",
    [RedisConnectionError("Error 61 connecting to localhost:6379. Connection refused."), RedisTimeoutError("timeout")],
)
async def test_a_redis_that_cannot_be_reached_pauses_the_next_ones_however_fast_it_failed(websocket, error):
    calls, redis = redis_that(raises=error)

    with redis:
        await publish_twice(websocket)

    assert len(calls) == 1


async def test_a_failure_that_came_at_once_pauses_nothing(patient_websocket):
    calls, redis = redis_that(raises=ConnectionError("Redis is down"))

    with redis:
        await publish_twice(patient_websocket)

    assert len(calls) == 2


async def test_a_publish_that_succeeds_pauses_nothing(websocket):
    calls, redis = redis_that()

    with redis:
        await publish_twice(websocket)

    assert len(calls) == 2


async def test_the_callers_cap_cancelling_a_stalled_publish_pauses_the_next_ones(websocket):
    calls, redis = redis_that(hangs=True)

    with redis:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.15):  # past PUBLISH_STALLED_SECONDS, before the helper's own timeout
                await websocket._publish_best_effort(ENVELOPE)
        await websocket._publish_best_effort(ENVELOPE)

    assert len(calls) == 1


async def test_a_cancellation_right_after_the_publish_started_pauses_nothing(patient_websocket):
    calls, redis = redis_that(hangs=True)

    with redis:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await patient_websocket._publish_best_effort(ENVELOPE)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await patient_websocket._publish_best_effort(ENVELOPE)

    assert len(calls) == 2


async def test_publishing_resumes_once_the_pause_is_over(websocket, monkeypatch):
    monkeypatch.setattr(websocket, "PUBLISH_PAUSE_SECONDS", 0.05)
    calls, redis = redis_that(raises=RedisConnectionError("refused"))

    with redis:
        await websocket._publish_best_effort(ENVELOPE)
        await websocket._publish_best_effort(ENVELOPE)  # paused
        await asyncio.sleep(0.06)
        await websocket._publish_best_effort(ENVELOPE)

    assert len(calls) == 2


def test_the_pause_holds_for_the_event_loop_it_was_tripped_on_only(websocket):
    calls, redis = redis_that(raises=RedisConnectionError("refused"))

    with redis:
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(publish_twice(websocket))  # the second one is skipped
        finally:
            loop.close()
        other_loop = asyncio.new_event_loop()
        try:
            other_loop.run_until_complete(websocket._publish_best_effort(ENVELOPE))
        finally:
            other_loop.close()

    assert len(calls) == 2


async def test_the_broadcast_helpers_go_through_the_breaker(websocket):
    calls, redis = redis_that(raises=RedisConnectionError("refused"))

    with redis:
        await websocket.broadcast_price_update("product-1", {"current_price": 1.0}, "user-1")
        await websocket.broadcast_alert({"id": "alert-1"}, "user-1")
        await websocket.broadcast_sentiment_update("product-1", {"sentiment_score": 0.5}, "user-1")

    assert [envelope["kwargs"]["message"]["type"] for envelope in calls] == ["price_update"]


async def test_the_helper_never_raises_when_the_bridge_cannot_be_imported(patient_websocket):
    with patch.dict("sys.modules", {"core.ws_bridge": None}):
        await patient_websocket._publish_best_effort(ENVELOPE)  # ImportError, swallowed and logged


async def test_a_publish_that_raises_is_logged_with_its_traceback_when_it_pauses_nothing(patient_websocket, caplog):
    _calls, redis = redis_that(raises=ValueError("bad payload"))

    with redis, caplog.at_level(logging.ERROR, logger="core.websocket"):
        await patient_websocket._publish_best_effort(ENVELOPE)

    [record] = [record for record in caplog.records if record.name == "core.websocket"]
    assert record.exc_info is not None
    assert "publish failed (swallowed)" in record.getMessage()


async def test_the_publish_timeout_still_bounds_a_publish(websocket):
    _calls, redis = redis_that(hangs=True)
    loop = asyncio.get_running_loop()

    with redis:
        started = loop.time()
        await websocket._publish_best_effort(ENVELOPE)
        elapsed = loop.time() - started

    assert 0.2 <= elapsed < 1.0
