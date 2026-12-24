"""
Every connection of the app's Celery to Redis has time limits (2026-12-23).

A Redis host that goes away without closing its connections (a move, a crash) leaves sockets that
nobody answers. The broker's sockets had no time limit, so a worker's next command on one waited
for ever and the worker took no job again; the results' had Celery's default of 120 s. With the
limits a dead connection is given up and opened again.

What is checked is what redis-py is given for each connection, not only that a setting has a
name: a name that Celery or kombu does not know is ignored without a word. No connection is made.
"""

import importlib
from unittest.mock import MagicMock

import pytest
from kombu.transport import redis as redis_transport

LIMITS = {
    "socket_timeout": 15,
    "socket_connect_timeout": 5,
    "socket_keepalive": True,
    "retry_on_timeout": True,
    "health_check_interval": 25,
}


@pytest.fixture
def celery_app(mock_core_config):
    # When this is the first import of workers.celery_app in the run, conftest's stand-in
    # settings are the ones it reads: give them a URL Celery can parse. Nothing connects to it.
    mock_core_config.settings.REDIS_URL = "redis://localhost:6379/15"
    return importlib.import_module("workers.celery_app").celery_app


@pytest.fixture
def broker_channel(celery_app, monkeypatch):
    """A channel to the broker as the worker, beat and the API open it, its client a stand-in."""
    monkeypatch.setattr(redis_transport.Channel, "_create_client", lambda channel, asynchronous=False: MagicMock())
    with celery_app.connection_for_write() as connection:
        yield connection.channel()


def test_the_broker_connections_have_the_limits(broker_channel):
    parameters = broker_channel._connparams()

    assert {name: parameters[name] for name in LIMITS} == LIMITS


def test_the_poller_checks_the_connection_as_often(broker_channel):
    # kombu gives up a read of the queues that is this much overdue, and opens a new connection.
    assert broker_channel.health_check_interval == LIMITS["health_check_interval"]


def test_the_results_connections_have_the_limits(celery_app):
    parameters = celery_app.backend.connparams

    assert {name: parameters.get(name) for name in LIMITS} == LIMITS


def test_a_result_that_cannot_be_read_is_not_retried_without_end(celery_app):
    # result_backend_always_retry has no last try by default, and GET /sentiment/tasks/{task_id}
    # reads a result in the API's event loop: every request would wait with it.
    assert not celery_app.conf.result_backend_always_retry


def test_kombu_reads_every_broker_option(celery_app):
    options = celery_app.conf.broker_transport_options

    assert set(options) <= set(redis_transport.Channel.from_transport_options)
    assert "visibility_timeout" in options  # without it, a task of over an hour is handed out twice
