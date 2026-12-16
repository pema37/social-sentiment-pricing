"""
workers-r2-3 (2026-12-11): a worker and beat log where their broker is once they start.

Since BUG-008 (2026-12-11) workers/celery_app.py takes REDIS_URL from core.config's settings,
which also read backend/.env: a worker or beat started from backend/ on a machine whose .env
holds another environment's settings joins that environment's broker, takes its tasks and,
for beat, sends its periodic tasks a second time. Nothing said so.

Now a worker (celeryd_after_setup: Celery has set up its logging by then) and beat
(beat_init) log the broker's transport, host and port, never its user name, password,
database path or query: workers.celery_app.broker_location().
"""

from __future__ import annotations

import importlib
from unittest.mock import MagicMock

import pytest
from celery.signals import beat_init, celeryd_after_setup

SECRET = "s3cret-Passw0rd"


@pytest.fixture
def celery_module(mock_core_config):
    # When this is the first import of workers.celery_app in the run, conftest's stand-in
    # settings are the ones it reads: give them a URL Celery can parse. Nothing connects to it.
    mock_core_config.settings.REDIS_URL = "redis://localhost:6379/15"
    return importlib.import_module("workers.celery_app")


@pytest.mark.parametrize(
    ("url", "location"),
    [
        (f"redis://:{SECRET}@redis.railway.internal:6380/2", "redis at redis.railway.internal:6380"),
        (f"rediss://default:{SECRET}@eu1-fine-cat.upstash.io:6379", "rediss at eu1-fine-cat.upstash.io:6379"),
        ("redis://localhost/0", "redis at localhost (default port)"),
        (f"redis://admin:{SECRET}@[::1]:6379/0", "redis at [::1]:6379"),
        (f"redis://:{SECRET}@cache.internal:6379/0?ssl_cert_reqs=required", "redis at cache.internal:6379"),
        ("memory://", "memory (no host)"),
        (f"redis://:{SECRET}@cache.internal:not-a-port/0", "an unreadable broker URL"),
        ("", "no broker URL"),
        (None, "no broker URL"),
    ],
)
def test_the_broker_location_names_the_transport_host_and_port_only(celery_module, url, location):
    assert celery_module.broker_location(url) == location


def logged(logger: MagicMock) -> list[str]:
    return [call.args[0] % call.args[1:] for call in logger.info.call_args_list]


@pytest.mark.parametrize(
    ("signal", "role"),
    [
        (celeryd_after_setup, "worker"),
        (beat_init, "beat"),
    ],
)
def test_a_starting_worker_or_beat_logs_its_broker_location(celery_module, monkeypatch, signal, role):
    logger = MagicMock()
    monkeypatch.setattr(celery_module, "logger", logger, raising=False)
    # Celery takes CELERY_BROKER_URL, when set, before its configuration (see the next test).
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)
    monkeypatch.setitem(
        celery_module.celery_app.conf, "broker_url", f"redis://default:{SECRET}@redis.railway.internal:6380/2"
    )

    signal.send(sender="celery@test-host", instance=None, conf=celery_module.celery_app.conf)

    assert logged(logger) == [f"Celery {role} broker: redis at redis.railway.internal:6380"]
    assert SECRET not in repr(logger.mock_calls)


def test_the_broker_logged_is_the_one_celery_connects_to(celery_module, monkeypatch):
    # docker-compose.yml sets CELERY_BROKER_URL, which Celery itself prefers to the
    # broker_url configured from REDIS_URL: that environment variable's broker is the one
    # the worker joins, and the one its log line names.
    logger = MagicMock()
    monkeypatch.setattr(celery_module, "logger", logger, raising=False)
    monkeypatch.setitem(celery_module.celery_app.conf, "broker_url", "redis://configured.internal:6379/0")
    monkeypatch.setenv("CELERY_BROKER_URL", f"redis://:{SECRET}@redis:6379/1")

    celeryd_after_setup.send(sender="celery@test-host", instance=None, conf=celery_module.celery_app.conf)

    assert logged(logger) == ["Celery worker broker: redis at redis:6379"]
    # The connection Celery would open (made, not opened: nothing connects here).
    assert celery_module.celery_app.connection_for_write().hostname == "redis"
    assert SECRET not in repr(logger.mock_calls)
