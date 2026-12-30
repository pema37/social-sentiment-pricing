"""
The API's subscriber notices a Redis that went away without a word (BUG-1125).

A Redis whose host moves or crashes does not close its connections. core.ws_bridge.subscribe_loop, which
hands every live update to the open dashboards, only listened: on a dead connection it heard nothing any
more, without an error, until the API was started again. Now it sends a PING when the channel is quiet,
and connects again when no answer comes.

The real redis client talks to a small Redis of the test, on this machine. The module is loaded from its
file, so that the copy with the test's settings and times is nobody else's.
"""

import asyncio
import contextlib
import importlib.util
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio

BRIDGE_FILE = Path(__file__).resolve().parents[1] / "core" / "ws_bridge.py"
EVENT = {"method": "broadcast", "kwargs": {"channel": "alerts", "message": {"type": "new_alert"}, "user_id": "u"}}


async def until(condition) -> None:
    async with asyncio.timeout(30):
        while not condition():
            await asyncio.sleep(0.01)


class SmallRedis:
    """A Redis with one channel. While it is `away`, it takes every connection and answers on none of them."""

    # To a command that is not here, OK. A subscriber's PING is answered as a message is.
    ANSWERS = {
        b"SUBSCRIBE": b"*3\r\n$9\r\nsubscribe\r\n$9\r\nws:events\r\n:1\r\n",
        b"PING": b"*2\r\n$4\r\npong\r\n$0\r\n\r\n",
    }

    def __init__(self):
        self.away = False
        self.connections = []

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.url = f"redis://127.0.0.1:{self._server.sockets[0].getsockname()[1]}/0"

    async def _serve(self, reader, writer) -> None:
        connection = SimpleNamespace(writer=writer, dead=self.away, commands=[])
        self.connections.append(connection)
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            while head := await reader.readline():  # "*<words>", then "$<length>" and the word for each
                words = [
                    (await reader.readexactly(int((await reader.readline())[1:]) + 2))[:-2]
                    for _ in range(int(head[1:]))
                ]
                connection.commands.append(words[0])
                if not connection.dead:
                    writer.write(self.ANSWERS.get(words[0], b"+OK\r\n"))

    def go_away(self, closing: bool = False) -> None:
        self.away = True
        for connection in self.connections:
            connection.dead = True
            if closing:
                connection.writer.close()

    def come_back(self) -> None:
        """For new connections: those from before stay dead."""
        self.away = False

    def subscribers(self) -> list:
        return [conn for conn in self.connections if not conn.dead and b"SUBSCRIBE" in conn.commands]

    def publish(self, envelope: dict) -> None:
        payload = json.dumps(envelope).encode()
        for connection in self.subscribers():
            connection.writer.write(
                b"*3\r\n$7\r\nmessage\r\n$9\r\nws:events\r\n$%d\r\n%s\r\n" % (len(payload), payload)
            )

    def close(self) -> None:
        self._server.close()
        for connection in self.connections:
            connection.writer.close()


@pytest_asyncio.fixture
async def redis_():
    server = SmallRedis()
    await server.start()
    yield server
    server.close()


@pytest_asyncio.fixture
async def subscribe(redis_, monkeypatch):
    """subscribe(quiet, answer): the subscriber, running with these times, and the envelopes it `received`."""
    sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda seconds: sleep(seconds / 50))  # its pause between two attempts
    spec = importlib.util.spec_from_file_location("bug_1125_ws_bridge", BRIDGE_FILE)
    bridge = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bridge)
    bridge.settings = SimpleNamespace(REDIS_URL=redis_.url)
    tasks, received = [], []

    async def dispatch(envelope):
        received.append(envelope)

    async def subscribe(quiet: float, answer: float) -> SimpleNamespace:
        bridge.SUBSCRIBE_QUIET_SECONDS, bridge.SUBSCRIBE_ANSWER_SECONDS = quiet, answer
        bridge._dispatch = dispatch
        tasks.append(asyncio.create_task(bridge.subscribe_loop()))
        await until(redis_.subscribers)
        return SimpleNamespace(task=tasks[0], received=received, logger=bridge.logger.name)

    yield subscribe
    for task in tasks:
        task.cancel()
    async with asyncio.timeout(10):
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.parametrize("closing", [False, True], ids=["without a word", "closing the connection"])
async def test_a_redis_that_went_away_is_connected_to_again(redis_, subscribe, closing):
    subscriber = await subscribe(quiet=0.1, answer=0.5)

    redis_.go_away(closing)
    await until(lambda: len(redis_.connections) >= 4)  # it gives up the dead one, and those that nobody answers
    redis_.come_back()
    await until(redis_.subscribers)
    redis_.publish(EVENT)
    await until(lambda: subscriber.received)

    assert subscriber.received == [EVENT]


async def test_a_quiet_channel_keeps_its_connection(redis_, subscribe, caplog):
    subscriber = await subscribe(quiet=0.05, answer=30)
    [connection] = redis_.connections

    await until(lambda: connection.commands.count(b"PING") >= 5)
    redis_.publish(EVENT)
    await until(lambda: subscriber.received)

    assert subscriber.received == [EVENT]
    assert redis_.connections == [connection]
    assert [r for r in caplog.records if r.name == subscriber.logger and r.levelno >= logging.WARNING] == []


async def test_the_end_of_the_application_does_not_wait_for_redis(redis_, subscribe, monkeypatch):
    monkeypatch.delattr(asyncio, "wait_for")  # up to Python 3.11 it can lose the cancellation: not to be used
    subscriber = await subscribe(quiet=0.05, answer=300)
    redis_.go_away()
    asked = redis_.connections[0].commands.count(b"PING")
    await until(lambda: redis_.connections[0].commands.count(b"PING") > asked)

    subscriber.task.cancel()

    async with asyncio.timeout(30):
        with pytest.raises(asyncio.CancelledError):
            await subscriber.task
