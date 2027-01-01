"""
A Redis that is away for long, or that goes away without a word, costs the worker no job (2026-12-23).

Four things the time limits of tests/test_r3b_worker_a_connection_settings.py do not show:

  * Celery gives up a broker it cannot reach after 100 tries, 47 minutes: the worker ends with an
    "Unrecoverable error" (with jobs running, its process even stays alive) and nothing starts it
    again. Beat has the same limit until it has sent its first job. Now neither gives up.
  * kombu 5.7.0 reads the queues twice on a connection that redis-py had to open again (see
    BrokerChannel in workers/celery_app.py): one of the two answers, a job that is in no list any
    more, was thrown away when the worker had no free process.
  * retry_on_timeout has to stay on for the broker. With it off, the first job an idle worker took
    after Redis had vanished was lost, and a job that had just ended ran again.
  * Celery 5.6.2 keeps the jobs that ran when the connection was lost in its list of those at work, and
    never counts their results. At the next deploy the worker needed a minute to end: the supervisor
    killed it, and a job that was at work then came back only 12 hours later (BUG-1066, 2026-12-30; seen
    with a real worker and Redis).

No Redis is needed: refused connections are simulated, and the vanished Redis is a socket of the test.
"""

import contextlib
import importlib
import multiprocessing
import socket
import threading
import time
from types import SimpleNamespace

import kombu
import pytest
import redis
from celery.beat import Scheduler
from celery.worker.consumer import Consumer
from kombu.asynchronous import Hub

A_DAY = 24 * 3600


@pytest.fixture
def celery_app(mock_core_config):
    # When this is the first import of workers.celery_app in the run, conftest's stand-in
    # settings are the ones it reads: give them a URL Celery can parse. Nothing connects to it.
    mock_core_config.settings.REDIS_URL = "redis://localhost:6379/15"
    return importlib.import_module("workers.celery_app").celery_app


@pytest.fixture
def a_day_without_redis(monkeypatch):
    """Redis refuses every connection for a day. The waits between two tries are added up, not waited."""
    outage = SimpleNamespace(waited=0.0, tries=0)

    def wait(seconds):
        outage.waited += seconds

    def connect(connection):
        if outage.waited < A_DAY:
            outage.tries += 1
            raise redis.exceptions.ConnectionError("connection refused")
        return "connected"

    monkeypatch.setattr("kombu.utils.functional.sleep", wait)
    monkeypatch.setattr(kombu.Connection, "_connection_factory", connect)
    return outage


def test_the_worker_waits_for_redis_as_long_as_it_takes(celery_app, a_day_without_redis):
    consumer = SimpleNamespace(app=celery_app, first_connection_attempt=False, broker_connection_retry_attempt=0)
    connection = celery_app.connection_for_read()

    assert Consumer.ensure_connected(consumer, connection) is connection

    assert a_day_without_redis.waited >= A_DAY
    assert a_day_without_redis.tries > 1000  # and it tried all the time: every 30 seconds


def test_beat_waits_for_redis_as_long_as_it_takes(celery_app, a_day_without_redis):
    scheduler = Scheduler(app=celery_app, lazy=True)

    assert scheduler._ensure_connected() is scheduler.connection

    assert a_day_without_redis.waited >= A_DAY


class QuietRedis:
    """
    A Redis on this machine with nothing in it. After vanish() the connections open then stay open,
    but nobody answers on them.
    """

    # Nothing for a BRPOP, which waits for a job. To a command that is not here, nil.
    ANSWERS = {b"PING": b"+PONG\r\n", b"BRPOP": b"", b"EXEC": b"*2\r\n:1\r\n:1\r\n"}

    def __init__(self):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"redis://127.0.0.1:{self.listener.getsockname()[1]}/0"
        self.connections = []
        self.commands = []  # those it answered
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        with contextlib.suppress(OSError):  # close()
            while True:
                connection = SimpleNamespace(socket=self.listener.accept()[0], gone=False)
                self.connections.append(connection)
                threading.Thread(target=self._answer, args=(connection,), daemon=True).start()

    def _answer(self, connection):
        with contextlib.suppress(OSError), connection.socket.makefile("rb") as received:
            while head := received.readline():  # "*<words>", then "$<length>" and the word for each
                words = [received.read(int(received.readline()[1:]) + 2)[:-2] for _ in range(int(head[1:]))]
                if not connection.gone:
                    self.commands.append(words)
                    connection.socket.sendall(self.ANSWERS.get(words[0], b"$-1\r\n"))

    def vanish(self):
        for connection in self.connections:
            connection.gone = True

    def close(self):
        for sock in [self.listener, *(connection.socket for connection in self.connections)]:
            with contextlib.suppress(OSError):  # closed already, or a listening socket on macOS
                sock.shutdown(socket.SHUT_RDWR)  # ends the thread that waits on it
            sock.close()


@pytest.fixture
def quiet_redis():
    server = QuietRedis()
    yield server
    server.close()


@pytest.fixture
def connection(celery_app, quiet_redis):
    """The app's own connection to it, with shorter limits: 2 s for an answer, a check after 0.05 s without use."""
    connection = celery_app.connection_for_read(
        quiet_redis.url, transport_options={"socket_timeout": 2, "health_check_interval": 0.05}
    )
    yield connection
    quiet_redis.close()
    with contextlib.suppress(Exception):  # an answer it waits for does not come any more
        connection.close()


def test_a_connection_that_died_while_the_worker_was_busy_is_read_once(connection, quiet_redis, monkeypatch):
    commands = []
    send_command = redis.Connection.send_command
    monkeypatch.setattr(
        redis.Connection,
        "send_command",
        lambda self, *words, **options: commands.append(words[0]) or send_command(self, *words, **options),
    )
    hub = Hub()
    channel = connection.default_channel
    connection.transport.register_with_event_loop(connection.connection, hub)
    quiet_redis.vanish()
    dead = len(quiet_redis.connections)
    time.sleep(0.1)  # every process is busy: nothing is read, and the connection is due for a check

    channel.basic_consume("celery", no_ack=False, callback=commands.append, consumer_tag="worker")
    for _round in range(4):  # a process is free again: the rounds of the worker's loop, without its waits
        for callback in list(hub.on_tick):
            callback()

    assert len(quiet_redis.connections) == dead + 1  # one was opened in its place
    assert commands.count("BRPOP") == 1
    assert channel._in_poll is channel.client.connection  # and its answer is waited for
    assert hub.readers.keys() == {channel.client.connection._sock.fileno()}


def test_a_job_taken_just_after_redis_vanished_is_noted_on_a_new_connection(connection, quiet_redis):
    # A worker that takes a job off its list notes it in "unacked", which brings the job back when the worker
    # dies. An idle worker's connection for that note was not used for long. Without the note the job is lost.
    channel = connection.default_channel
    job = SimpleNamespace(delivery_info={"exchange": "celery", "routing_key": "celery"}, _raw={"body": "a job"})
    channel.qos.append(job, "before")
    channel.qos.ack("before")
    quiet_redis.vanish()
    time.sleep(0.1)

    channel.qos.append(job, "after")

    assert [b"HSET", b"unacked", b"after"] in [words[:3] for words in quiet_redis.commands]
    channel.qos.ack("after")  # so that closing the channel gives nothing back


class AJob:
    """One Celery has given to a process of the worker."""

    def __init__(self, id_, worker_pid):
        self.id, self.name, self.worker_pid = id_, "a.job", worker_pid


def test_a_worker_that_has_connected_again_forgets_the_jobs_it_lost(celery_app):
    from celery.worker import state

    taken = {pid: multiprocessing.Value("i", 5) for pid in (11, 12)}  # results of each process, as it is told
    pool = SimpleNamespace(is_green=False, _pool=SimpleNamespace(_on_ready_counters=taken))
    controller = SimpleNamespace(use_eventloop=True)
    consumer = Consumer(lambda _: None, app=celery_app, hostname="worker@here", pool=pool, controller=controller)
    [forgets] = [step for step in consumer.steps if step.name == "workers.celery_app.ForgetLostJobs"]
    assert consumer.steps.index(forgets) < len(consumer.steps) - 1  # the last one takes the jobs
    assert consumer.steps[-1].last

    lost = [AJob("one", 11), AJob("of a process that is gone", 13)]
    try:
        for job in lost:
            state.task_accepted(job)
        forgets.start(consumer)
        assert (state.requests, list(state.active_requests)) == ({}, [])
        assert {pid: counter.value for pid, counter in taken.items()} == {11: 6, 12: 5}
    finally:
        state.reset_state()
