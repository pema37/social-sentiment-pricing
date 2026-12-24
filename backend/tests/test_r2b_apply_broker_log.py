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
import weakref
from unittest.mock import MagicMock

import celery.signals
import pytest
import structlog
from celery.signals import beat_init, celeryd_after_setup
from celery.utils.dispatch import Signal

SECRET = "s3cret-Passw0rd"


def of_another_copy(receiver, module) -> bool:
    """A receiver (or a weak reference to one) defined in a copy of the module other than this one."""
    function = receiver() if isinstance(receiver, weakref.ReferenceType) else receiver
    of_this_copy = getattr(function, "__globals__", None) is vars(module)
    return getattr(function, "__module__", None) == module.__name__ and not of_this_copy


@pytest.fixture
def celery_module(mock_core_config, monkeypatch):
    # When this is the first import of workers.celery_app in the run, conftest's stand-in
    # settings are the ones it reads: give them a URL Celery can parse. Nothing connects to it.
    mock_core_config.settings.REDIS_URL = "redis://localhost:6379/15"
    module = importlib.import_module("workers.celery_app")
    # The receivers below say that this process is a worker or beat, and leave its mark in the
    # Redis of REDIS_URL (BUG-939). Afterwards it must be neither again.
    monkeypatch.setattr(module.heartbeat, "_leaves", {})
    # beat_init also configures the app's logging and Sentry (review B2, 2026-12-21; tested in
    # tests/test_r3b_workerobs_celery_signals.py): not in this test process, which they would
    # change for the tests after this file.
    monkeypatch.setattr(module, "configure_app_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(module, "configure_app_sentry", lambda: None)
    # Nor through another copy of the module: a test file that imported it afresh and took it
    # out of sys.modules again leaves its receivers connected to Celery's signals, which are
    # global, until the garbage collector frees it (as in tests/test_r3b_workerobs_celery_signals.py).
    for signal in vars(celery.signals).values():
        if isinstance(signal, Signal):
            kept = [entry for entry in signal.receivers if not of_another_copy(entry[1], module)]
            if len(kept) < len(signal.receivers):
                # True, now and after the test: the list that comes back may have receivers that died meanwhile
                signal._dead_receivers = True
                monkeypatch.setattr(signal, "_dead_receivers", True)
                monkeypatch.setattr(signal, "receivers", kept)
                signal.sender_receivers_cache.clear()
    yield module
    structlog.contextvars.unbind_contextvars("component")  # this process is no worker and no beat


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
