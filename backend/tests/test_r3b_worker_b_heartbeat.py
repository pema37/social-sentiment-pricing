"""
The worker and beat leave a mark in Redis when a job is taken and when one is sent (BUG-939, 2026-12-23).

On staging the Celery worker took no job for 42 days while its process ran on: that a process exists
says nothing. workers/heartbeat.py keeps the time of the last job a worker process started or ended,
and of the last one beat sent. The supervisor and GET /health/detailed read them.

What must hold: a mark never raises into a job, never holds one up for longer than its time limits
(2 s to connect, 2 s for an answer, one try), is written at most once every 15 s in a process, uses
no connection a pool child could have inherited through fork, and is left only by the worker's
processes and by beat.

Redis is a socket of the test that keeps what it is given and notes every command.
"""

import asyncio
import contextlib
import importlib
import logging
import socket
import threading
import time
import weakref
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import redis
import structlog
from celery.signals import after_task_publish, beat_init, task_postrun, task_prerun, worker_process_init

PASSWORD = "s3cret-Passw0rd"
NOW = 1_766_500_000
WORKER_MARK, BEAT_MARK = "ssp:worker:last_job_at", "ssp:beat:last_sent_at"


class RedisServer:
    """As much of a Redis as the marks need. With answers=False it takes connections and says nothing."""

    def __init__(self, answers=True):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.url = f"redis://:{PASSWORD}@127.0.0.1:{self.port}/3"
        self.answers = answers
        self.kept = {}
        self.commands = []  # (number of the connection, the command's words)
        self.connections = []
        self.addresses = []  # where each comes from
        self.closed = []  # an event for each connection: the other side has closed it
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        with contextlib.suppress(OSError):  # close()
            while True:
                connection, address = self.listener.accept()
                self.connections.append(connection)
                self.closed.append(threading.Event())
                self.addresses.append(address)
                threading.Thread(target=self._serve, args=(len(self.connections) - 1,), daemon=True).start()

    def _serve(self, number):
        connection = self.connections[number]
        with contextlib.suppress(OSError), connection.makefile("rb") as received:
            while head := received.readline():  # "*<words>", then "$<length>" and the word for each
                words = [received.read(int(received.readline()[1:]) + 2)[:-2].decode() for _ in range(int(head[1:]))]
                if self.answers:
                    self.commands.append((number, words))
                    connection.sendall(self._answer(words))
        self.closed[number].set()

    def _answer(self, words):
        if words[0] == "SET":
            self.kept[words[1]] = words[2]
        if words[0] != "MGET":
            return b"+OK\r\n"
        values = [self.kept.get(key) for key in words[1:]]
        texts = [b"$-1\r\n" if value is None else b"$%d\r\n%s\r\n" % (len(value), value.encode()) for value in values]
        return b"*%d\r\n" % len(texts) + b"".join(texts)

    def sets(self):
        return [words[1:] for _, words in self.commands if words[0] == "SET"]

    def count_connections(self):
        """It takes them in their order: once it has taken one more, none of those before is still waiting."""
        with socket.create_connection(("127.0.0.1", self.port)) as one_more:
            while one_more.getsockname() not in self.addresses:
                time.sleep(0.01)
            return self.addresses.index(one_more.getsockname())

    def close(self):
        for sock in [self.listener, *self.connections]:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            sock.close()


@pytest.fixture
def server():
    server = RedisServer()
    yield server
    server.close()


@pytest.fixture
def clock():
    """What the module takes for `time`: it moves only when the test moves it."""
    clock = SimpleNamespace(passed=0.0)
    clock.time = lambda: NOW + clock.passed + 0.7
    clock.monotonic = lambda: 100.0 + clock.passed
    return clock


@pytest.fixture
def heartbeat(mock_core_config, monkeypatch, server, clock):
    module = importlib.import_module("workers.heartbeat")
    monkeypatch.setattr(module, "settings", SimpleNamespace(REDIS_URL=server.url))
    monkeypatch.setattr(module, "time", clock)
    # As in a process that has just started
    monkeypatch.setattr(module, "_leaves", {})
    monkeypatch.setattr(module, "_last", {})
    return module


@pytest.fixture
def worker_process(heartbeat):
    """This process is one of the worker's pool."""
    heartbeat.this_process_leaves(WORKER_MARK)


# =====================================================================
# Writing
# =====================================================================


@pytest.mark.parametrize("mark", [WORKER_MARK, BEAT_MARK])
def test_a_mark_is_the_time_as_text_and_is_kept_for_a_week(heartbeat, server, mark):
    heartbeat.this_process_leaves(mark)

    heartbeat.leave(mark)

    assert server.sets() == [[mark, str(NOW), "EX", str(7 * 24 * 3600)]]


def test_a_process_leaves_only_its_own_mark(heartbeat, server, monkeypatch):
    heartbeat.leave(WORKER_MARK)  # a task run without a worker, in the API or in a test
    heartbeat.this_process_leaves(WORKER_MARK)
    heartbeat.leave(BEAT_MARK)  # a job sent by a task
    monkeypatch.setattr(heartbeat.os, "getpid", lambda pid=heartbeat.os.getpid(): pid + 1)
    heartbeat.leave(WORKER_MARK)  # a process that has inherited it through fork

    assert server.sets() == []


def test_a_process_writes_a_mark_at_most_every_15_seconds(heartbeat, worker_process, server, clock):
    for clock.passed in (0, 1, 14.9, 15, 20, 29.9, 30):
        heartbeat.leave(WORKER_MARK)

    assert [value for _, value, *_ in server.sets()] == [str(NOW), str(NOW + 15), str(NOW + 30)]


def test_each_process_counts_for_itself(heartbeat, worker_process, server, monkeypatch):
    # A pool child is forked with what its parent has noted.
    heartbeat.leave(WORKER_MARK)
    monkeypatch.setattr(heartbeat.os, "getpid", lambda pid=heartbeat.os.getpid(): pid + 1)
    heartbeat.this_process_leaves(WORKER_MARK)

    heartbeat.leave(WORKER_MARK)
    heartbeat.leave(WORKER_MARK)

    assert len(server.sets()) == 2


def test_no_connection_is_kept_that_a_child_could_inherit(heartbeat, worker_process, server, clock):
    heartbeat.leave(WORKER_MARK)
    assert server.closed[0].wait(30)
    clock.passed = 15
    heartbeat.leave(WORKER_MARK)

    assert server.count_connections() == 2
    assert server.closed[1].wait(30)


# =====================================================================
# Redis does not answer
# =====================================================================


def test_redis_has_2_seconds_to_connect_and_2_for_an_answer(heartbeat, worker_process, monkeypatch):
    given = []
    monkeypatch.setattr(redis.Redis, "from_url", lambda url, **options: given.append(options) or MagicMock())

    heartbeat.leave(WORKER_MARK)
    heartbeat.read_marks()

    assert [(options["socket_connect_timeout"], options["socket_timeout"]) for options in given] == [(2, 2)] * 2


def test_a_redis_that_cannot_be_reached_is_tried_once(heartbeat, worker_process, monkeypatch):
    # Its host has moved: each try takes the whole time limit, and the job waits for it.
    tries = []

    def connect(self, address):
        tries.append(address)
        raise TimeoutError("timed out")

    monkeypatch.setattr(socket.socket, "connect", connect)

    heartbeat.leave(WORKER_MARK)

    assert len(tries) == 1


def test_a_redis_that_says_nothing_is_asked_once_and_the_job_goes_on(
    heartbeat, worker_process, clock, monkeypatch, caplog
):
    silent = RedisServer(answers=False)
    monkeypatch.setattr(heartbeat, "settings", SimpleNamespace(REDIS_URL=silent.url))
    monkeypatch.setattr(heartbeat, "TIME_LIMIT", 0.2)
    try:
        with caplog.at_level(logging.DEBUG, logger="workers.heartbeat"):
            heartbeat.leave(WORKER_MARK)  # returns, and does not raise
            clock.passed = 14
            heartbeat.leave(WORKER_MARK)  # the job's end, 14 s later: a try that failed counts too

        assert silent.count_connections() == 1
        assert "TimeoutError" in caplog.text
    finally:
        silent.close()


def test_a_failure_is_logged_by_its_type_and_not_for_every_job(heartbeat, worker_process, server, clock, caplog):
    server.close()  # nobody listens on its port any more

    with caplog.at_level(logging.DEBUG, logger="workers.heartbeat"):
        for clock.passed in range(0, 600, 15):  # 40 jobs, each with a try of its own
            heartbeat.leave(WORKER_MARK)

    lines = [record for record in caplog.records if record.name == "workers.heartbeat"]
    assert [line.levelno for line in lines] == [logging.WARNING] * 2  # one in 5 minutes
    assert all("ConnectionError" in line.getMessage() for line in lines)
    for secret in (PASSWORD, "127.0.0.1", str(server.port)):
        assert secret not in caplog.text


# =====================================================================
# Reading
# =====================================================================


def test_both_marks_are_read_with_one_command(heartbeat, server):
    server.kept = {WORKER_MARK: "1766499990", BEAT_MARK: "1766499700"}

    marks = heartbeat.read_marks()

    assert (marks.worker, marks.beat) == ("1766499990", "1766499700")
    assert [words for _, words in server.commands if words[0] == "MGET"] == [["MGET", WORKER_MARK, BEAT_MARK]]


def test_a_mark_that_is_not_there_is_not_a_redis_that_does_not_answer(heartbeat, server):
    marks = heartbeat.read_marks()
    assert marks is not None and (marks.worker, marks.beat) == (None, None)

    server.close()
    assert heartbeat.read_marks() is None


@pytest.mark.parametrize(
    ("mark", "seconds"),
    [
        (str(NOW - 90), 90),
        (str(NOW), 0),
        (str(NOW + 5), 0),  # written by a machine whose clock is ahead
        (None, None),
        ("", None),
        ("not a time", None),
    ],
)
def test_how_old_a_mark_is(heartbeat, mark, seconds):
    assert heartbeat.seconds_since(mark) == seconds


# =====================================================================
# Celery's signals leave the marks
# =====================================================================


class Sender:
    """A task or beat's service (Celery keys a cache on senders: hashable)."""

    name = "workers.tasks.sync_tasks.recover_stuck_syncs"


def belongs_to(module, receiver) -> bool:
    """Whether a signal's receiver (or a weak reference to one) is a function of this copy of the module."""
    function = receiver() if isinstance(receiver, weakref.ReferenceType) else receiver
    return getattr(function, "__globals__", None) is vars(module)


@pytest.fixture
def celery_module(heartbeat, mock_core_config, monkeypatch):
    # When this is the first import of workers.celery_app in the run, conftest's stand-in
    # settings are the ones it reads: give them a URL Celery can parse. Nothing connects to it.
    mock_core_config.settings.REDIS_URL = "redis://localhost:6379/15"
    module = importlib.import_module("workers.celery_app")
    monkeypatch.setattr(module, "heartbeat", heartbeat, raising=False)
    # Nobody else hears these signals, which are global. A test file that imported the module afresh and
    # took it out of sys.modules again (tests/test_r3_mail_b_sentry_events.py) leaves its copy's receivers
    # connected until the garbage collector frees them. That copy would take this process for one of the
    # worker's and for beat, and write both marks to the Redis of REDIS_URL, which backend/.env may name.
    for signal in (after_task_publish, beat_init, task_postrun, task_prerun, worker_process_init):
        own = [entry for entry in signal.receivers if belongs_to(module, entry[1])]
        # True, now and after the test: the list that comes back may have receivers that died meanwhile
        signal._dead_receivers = True
        monkeypatch.setattr(signal, "_dead_receivers", True)
        monkeypatch.setattr(signal, "receivers", own)
        signal.sender_receivers_cache.clear()
    # What the same signals set up in a pool child and in beat is not for this process
    monkeypatch.setattr(module, "configure_app_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(module, "configure_app_sentry", lambda: None)
    monkeypatch.setattr(module.schedule_watch, "look", lambda app: None)  # tests/test_r3b_worker_b_overdue.py
    loops = []
    monkeypatch.setattr(asyncio, "set_event_loop", loops.append)
    yield module
    for loop in loops:
        loop.close()
    structlog.contextvars.unbind_contextvars("component")  # this process is no worker and no beat


@pytest.mark.parametrize("signal", [task_prerun, task_postrun], ids=["it starts", "it ends"])
def test_a_job_leaves_the_worker_s_mark_when(celery_module, server, signal):
    job = {"sender": Sender(), "task_id": "6d89e3c5", "task": Sender(), "args": (), "kwargs": {}}
    signal.send(**job)
    assert server.sets() == []  # not in a process of the worker

    worker_process_init.send(sender=None)
    signal.send(**job)

    assert [key for key, *_ in server.sets()] == [WORKER_MARK]


def test_what_beat_publishes_leaves_beat_s_mark(celery_module, server):
    job = {"sender": Sender.name, "body": (), "exchange": "", "routing_key": "celery"}
    after_task_publish.send(**job)
    assert server.sets() == []  # the API queues a job

    beat_init.send(sender=Sender())
    after_task_publish.send(**job)

    assert [key for key, *_ in server.sets()] == [BEAT_MARK]
