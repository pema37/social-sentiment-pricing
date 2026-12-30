"""
The Celery worker and beat log in the app's format and report to Sentry (review B2, 2026-12-21).

core.logging.configure_logging() and core.sentry.configure_sentry() ran only in main.py. The
worker and beat (sentiment scoring, automatic applies, product sync, outcome measurement,
credential health, the alert evaluator) logged in Celery's own text format and reported no
error to Sentry, and a failed task left no line of the app's own. workers/celery_app.py now
connects:

  * setup_logging: with a receiver, Celery sets up no logging of its own (in the worker's
    main process and in beat), and the receiver applies the app's configuration. Celery's
    own lines (a task received, succeeded, failed) are kept, in the app's format, and so
    are the pool's error lines (a pool child that died), at ERROR as under Celery's set-up;
  * worker_process_init (each pool child, where the tasks run) and beat_init: the app's
    logging and Sentry, as main.py starts them: once per process (a second call changes
    nothing), never raising (a failure is logged by its type and the process runs on), and
    Sentry only with a SENTRY_DSN;
  * task_failure: one ERROR line per failed task with the task's name, its id and the
    exception's type, never the task's arguments or the exception's text. The name and the
    type are in the line's template and the id is its argument, so that Sentry's logging
    integration makes one issue per task and type of exception;
  * task_prerun / task_postrun: while a task runs, its id is the correlation_id of its lines
    (a process's own id was generated once and inherited by every pool child).

And since 2026-12-29 (BUG-942: a failure reached Sentry without its stack trace, and a hard time
limit or a pool child that died did not reach it at all):

  * the failure's line makes one event, with the exception and its frames, without its text;
  * celeryd_after_setup: with a SENTRY_DSN the worker's main process starts Sentry too, before
    its pool forks, and its lines make one event for each hard time limit and for each child
    that died, none for the lines that repeat those or hold a job's data;
  * worker_before_create_process and worker_process_shutdown: the events that wait are sent
    before a child is forked and before one ends; task_prerun: a task's events hold nothing of
    the tasks before it.

And Celery's own line about a task that failed or is tried again repeats nothing that a library's
exception says, and both lines name the error that was raised, not the parent class that Celery
hands on for one it cannot pickle (BUG-833).

Nothing is sent to Sentry: sentry_sdk.init is replaced by a recorder, or given a transport
that only records. core/logging.py and core/sentry.py are loaded from their files on
conftest's mocked settings (as tests/test_r3b_sentry_scrubbing.py loads them), or replaced
by stand-ins that count their calls. Only the receivers of the copy of workers.celery_app in
sys.modules run (hide_the_receivers_of_other_copies).
"""

import asyncio
import importlib
import importlib.util
import inspect
import json
import logging
import os
import sys
import types
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import billiard.pool
import celery.signals
import celery.worker.state
import httpx
import kombu.utils.encoding
import pytest
import sentry_sdk
import sentry_sdk.integrations
import sentry_sdk.integrations.logging
import structlog
from billiard import util as billiard_util
from billiard.exceptions import TimeLimitExceeded
from celery import Celery
from celery.app.log import Logging
from celery.app.trace import build_tracer
from celery.exceptions import Ignore, Reject, SoftTimeLimitExceeded, WorkerLostError
from celery.signals import (
    beat_init,
    celeryd_after_setup,
    setup_logging,
    task_failure,
    task_postrun,
    task_prerun,
    worker_before_create_process,
    worker_process_init,
    worker_process_shutdown,
)
from celery.utils.dispatch import Signal
from celery.utils.log import ColorFormatter
from celery.utils.serialization import UnpickleableExceptionWrapper
from fastapi import HTTPException
from kombu.exceptions import OperationalError
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.transport import Transport

CORE = Path(__file__).resolve().parents[1] / "core"

FAKE_DSN = "https://public-key@sentry.invalid/1"  # names no reachable host; nothing is sent anyway
TASK = "workers.tasks.sync_tasks.sync_integration_products"
TASK_ID = "6d89e3c5-826b-4bf1-a3ee-219e0b6fa9b9"
OTHER_TASK_ID = "0f6c0d3e-0000-4000-8000-000000000001"
SECRET_ARG = "merchant-secret-argument-4711"
SECRET_KWARG = "merchant.kwarg@example.com"
SECRET_TEXT = "exception text naming merchant-secret-7c1"
SECRETS = (SECRET_ARG, SECRET_KWARG, SECRET_TEXT)
CELERY_FORMAT = "[%(asctime)s: %(levelname)s/%(processName)s] %(message)s"  # Celery's default


class MerchantDataError(Exception):
    """An exception of the app's own, whose text carries a merchant's data."""


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def of_another_copy(receiver, module) -> bool:
    """A receiver (or a weak reference to one) defined in a copy of the module other than this one."""
    function = receiver() if isinstance(receiver, weakref.ReferenceType) else receiver
    of_this_copy = getattr(function, "__globals__", None) is vars(module)
    return getattr(function, "__module__", None) == module.__name__ and not of_this_copy


def hide_the_receivers_of_other_copies(module, monkeypatch) -> None:
    """
    Some test files import workers.celery_app afresh and then take that copy out of sys.modules
    (tests/test_r3_mail_b_sentry_events.py imports main.py on fresh application modules). Until
    the garbage collector frees such a copy, its receivers stay connected to Celery's signals,
    which are global, and run beside this copy's, with guards that no test resets (2026-12-21:
    a second configure_sentry() in a test of this file). For the test, the signals have none.
    """
    for signal in vars(celery.signals).values():
        if isinstance(signal, Signal):
            kept = [entry for entry in signal.receivers if not of_another_copy(entry[1], module)]
            if len(kept) < len(signal.receivers):
                # True, now and after the test: the list that comes back may have receivers that died meanwhile
                signal._dead_receivers = True
                monkeypatch.setattr(signal, "_dead_receivers", True)
                monkeypatch.setattr(signal, "receivers", kept)
                signal.sender_receivers_cache.clear()


# =====================================================================
# Fixtures
# =====================================================================


@pytest.fixture
def celery_module(mock_core_config, monkeypatch):
    # When this is the first import of workers.celery_app in the run, conftest's stand-in
    # settings are the ones it reads: give them a URL Celery can parse. Nothing connects to it.
    mock_core_config.settings.REDIS_URL = "redis://localhost:6379/15"
    module = importlib.import_module("workers.celery_app")
    # The receivers below say that this process is a worker or beat, and leave its mark in the
    # Redis of REDIS_URL (BUG-939). Afterwards it must be neither again.
    monkeypatch.setattr(module.heartbeat, "_leaves", {})
    # Each test starts as a process that has configured nothing yet (another test file may
    # have sent beat_init in this process).
    monkeypatch.setattr(module, "_logging_configured_in", None, raising=False)
    monkeypatch.setattr(module, "_sentry_configured_in", None, raising=False)
    monkeypatch.setattr(module, "_kills_told", 0, raising=False)
    monkeypatch.setattr(module, "_correlation_tokens", {}, raising=False)
    hide_the_receivers_of_other_copies(module, monkeypatch)
    yield module
    structlog.contextvars.unbind_contextvars("component")  # this process is no worker and no beat


@pytest.fixture
def stand_ins(monkeypatch, logging_left_as_it_was):
    """core.logging and core.sentry replaced by stand-ins that record their calls, in order."""
    calls = []
    core_logging = types.ModuleType("core.logging")
    core_logging.configure_logging = lambda: calls.append("configure_logging")
    core_sentry = types.ModuleType("core.sentry")
    core_sentry.configure_sentry = lambda **options: calls.append("configure_sentry")
    monkeypatch.setitem(sys.modules, "core.logging", core_logging)
    monkeypatch.setitem(sys.modules, "core.sentry", core_sentry)
    return calls


@pytest.fixture
def real_core(mock_core_config, monkeypatch, logging_left_as_it_was):
    """core/logging.py and core/sentry.py from their files, as the receivers import them."""
    settings = mock_core_config.settings
    settings.LOG_LEVEL, settings.LOG_FORMAT = "INFO", "json"
    settings.APP_NAME, settings.APP_VERSION, settings.ENVIRONMENT = "actualprice", "1.2.3", "test"
    settings.SENTRY_DSN = None
    settings.SENTRY_TRACES_SAMPLE_RATE, settings.SENTRY_PROFILES_SAMPLE_RATE = 0.0, 0.0
    core_logging = load("r3b_workerobs_core_logging", CORE / "logging.py")
    monkeypatch.setitem(sys.modules, "core.logging", core_logging)
    core_sentry = load("r3b_workerobs_core_sentry", CORE / "sentry.py")
    monkeypatch.setitem(sys.modules, "core.sentry", core_sentry)
    return SimpleNamespace(settings=settings, logging=core_logging, sentry=core_sentry)


@pytest.fixture
def logging_left_as_it_was(monkeypatch):
    """Configuring logging changes the process: put back the loggers it touches, structlog, billiard's logger."""
    names = (
        "",
        "celery.app.trace",
        "multiprocessing",
        "uvicorn",
        "uvicorn.error",
        "uvicorn.access",
        "uvicorn.asgi",
        "sqlalchemy.engine",
        "httpx",
        "httpcore",
        "httpx2",
        "httpcore2",
    )
    saved = {
        name: (
            list(logging.getLogger(name).handlers),
            list(logging.getLogger(name).filters),
            logging.getLogger(name).level,
            logging.getLogger(name).propagate,
        )
        for name in names
    }
    structlog_config = structlog.get_config() if structlog.is_configured() else None
    monkeypatch.setattr(billiard_util, "_logger", billiard_util._logger)
    monkeypatch.setattr(kombu.utils.encoding, "default_encoding_file", kombu.utils.encoding.default_encoding_file)
    yield
    for name, (handlers, filters, level, propagate) in saved.items():
        logger = logging.getLogger(name)
        logger.handlers[:] = handlers
        logger.filters[:] = filters
        logger.setLevel(level)
        logger.propagate = propagate
    if structlog_config is None:
        structlog.reset_defaults()
    else:
        structlog.configure(**structlog_config)


class Recorder(Transport):
    """A Sentry transport that keeps every envelope the SDK would send, and sends nothing."""

    def __init__(self, options=None):
        super().__init__(options)
        self.envelopes = []

    def capture_envelope(self, envelope) -> None:
        self.envelopes.append(envelope)

    def errors(self) -> list[dict]:
        return [event for envelope in self.envelopes if (event := envelope.get_event()) is not None]

    def text(self) -> str:
        return "\n".join(envelope.serialize().decode("utf-8", "replace") for envelope in self.envelopes)


class Sender:
    """A task or beat's service, as a signal's sender (Celery keys a cache on senders: hashable)."""

    def __init__(self, name: str = ""):
        self.name = name


def fail(exception, name=TASK, task_id=TASK_ID):
    """What Celery sends when a task fails: the task, its id, the exception, the task's arguments."""
    task_failure.send(
        sender=Sender(name),
        task_id=task_id,
        exception=exception,
        args=(SECRET_ARG,),
        kwargs={"email": SECRET_KWARG},
        traceback=None,
        einfo=None,
    )


def lines_of(caplog, logger="workers.celery_app"):
    return [record for record in caplog.records if record.name == logger]


# =====================================================================
# The receivers are connected
# =====================================================================


def test_each_signal_has_its_receiver(celery_module):
    for signal, receiver in (
        (setup_logging, celery_module.use_the_apps_logging),
        (worker_process_init, celery_module.configure_worker_process),
        (beat_init, celery_module.configure_beat),
        (task_failure, celery_module.log_task_failure),
    ):
        assert receiver in signal._live_receivers(None), signal.name


def test_the_pool_and_task_signals_have_their_receivers(celery_module):
    for signal, receiver in (
        (celeryd_after_setup, celery_module.start_sentry_before_the_pool),
        (worker_before_create_process, celery_module.send_the_waiting_events),
        (worker_process_shutdown, celery_module.send_the_waiting_events),
        (task_prerun, celery_module.begin_a_new_sentry_scope),
        (task_prerun, celery_module.correlate_lines_with_the_task),
        (task_postrun, celery_module.end_the_tasks_correlation),
    ):
        assert receiver in signal._live_receivers(None), signal.name


# =====================================================================
# setup_logging: the app's configuration instead of Celery's
# =====================================================================


@pytest.mark.usefixtures("logging_left_as_it_was")
def test_celerys_own_logging_set_up_gives_way_to_the_apps(celery_module, real_core, monkeypatch, capsys):
    # What a starting worker (main process) or beat runs, with Celery's default format
    monkeypatch.setattr(Logging, "_setup", False)
    for name in ("_MP_FORK_LOGLEVEL_", "_MP_FORK_LOGFILE_", "_MP_FORK_LOGFORMAT_"):
        monkeypatch.setenv(name, "")

    handled = celery_module.celery_app.log.setup_logging_subsystem(loglevel="INFO", format=CELERY_FORMAT)

    assert handled, "Celery set up its own logging: the receiver was not called"
    [handler] = logging.getLogger().handlers
    assert isinstance(handler.formatter, structlog.stdlib.ProcessorFormatter)
    assert not isinstance(handler.formatter, ColorFormatter)

    # Celery's own lines are kept, in the app's format
    logging.getLogger("celery.worker.strategy").info("Task %s[%s] received", TASK, TASK_ID)
    logging.getLogger("celery.app.trace").info("Task %s[%s] succeeded in %ss: %r", TASK, TASK_ID, 0.01, "done")
    # The pool's errors (Celery gave billiard's logger a handler at ERROR; it does not propagate)
    pool = logging.getLogger("multiprocessing")
    pool.error("Process %r pid:%r exited with %r", "ForkPoolWorker-1", 4242, "signal 9 (SIGKILL)")
    pool.info("Supervisor: cleaning up worker %d", 0)

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    by_event = {line["event"]: line for line in lines}
    received = by_event[f"Task {TASK}[{TASK_ID}] received"]
    assert (received["level"], received["logger"], received["app"]) == ("info", "celery.worker.strategy", "actualprice")
    assert f"Task {TASK}[{TASK_ID}] succeeded in 0.01s: 'done'" in by_event
    died = by_event["Process 'ForkPoolWorker-1' pid:4242 exited with 'signal 9 (SIGKILL)'"]
    assert (died["level"], died["logger"]) == ("error", "multiprocessing")
    assert "Supervisor: cleaning up worker 0" not in by_event


@pytest.mark.usefixtures("logging_left_as_it_was")
@pytest.mark.parametrize(
    ("receiver", "component"),
    [("log_worker_broker", "worker"), ("configure_worker_process", "worker"), ("log_beat_broker", "beat")],
)
def test_every_line_names_the_process_it_comes_from(celery_module, real_core, monkeypatch, capsys, receiver, component):
    """The API, the worker and beat write to one log (BUG-943)."""
    monkeypatch.setattr(celery_module, "configure_app_sentry", lambda: None)
    celery_module.configure_app_logging()
    logging.getLogger("celery.app.trace").warning("a line of the API")

    getattr(celery_module, receiver)()
    logging.getLogger("celery.app.trace").warning("a line of this process")

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    names = {line["event"]: line.get("component") for line in lines}
    assert names["a line of the API"] is None
    assert names["a line of this process"] == component


def test_celerys_logging_signal_configures_logging_and_not_sentry(celery_module, stand_ins):
    celery_module.use_the_apps_logging(loglevel=logging.INFO, logfile=None, format=CELERY_FORMAT, colorize=False)

    assert stand_ins == ["configure_logging"]


@pytest.mark.usefixtures("logging_left_as_it_was")
def test_without_the_apps_logging_the_process_still_logs_in_celerys_format(celery_module, stand_ins, monkeypatch):
    def broken():
        raise RuntimeError(SECRET_TEXT)

    monkeypatch.setattr(sys.modules["core.logging"], "configure_logging", broken)
    logging.getLogger().handlers[:] = []  # Celery set up none: it left that to the receiver

    celery_module.use_the_apps_logging(loglevel=logging.INFO, logfile=None, format=CELERY_FORMAT, colorize=False)

    [handler] = logging.getLogger().handlers
    assert handler.formatter._fmt == CELERY_FORMAT
    assert logging.getLogger().level == logging.INFO


@pytest.mark.usefixtures("logging_left_as_it_was")
def test_a_format_logging_does_not_take_falls_back_to_celerys_default(celery_module, stand_ins, monkeypatch):
    def broken():
        raise RuntimeError(SECRET_TEXT)

    monkeypatch.setattr(sys.modules["core.logging"], "configure_logging", broken)
    logging.getLogger().handlers[:] = []

    # A format without a single %(field)s: logging refuses it (ValueError)
    celery_module.use_the_apps_logging(loglevel=logging.INFO, logfile=None, format="no field", colorize=False)

    [handler] = logging.getLogger().handlers
    assert handler.formatter._fmt == CELERY_FORMAT


# =====================================================================
# worker_process_init and beat_init: logging and Sentry, once per process
# =====================================================================


def test_a_pool_child_configures_logging_and_sentry_once(celery_module, stand_ins, monkeypatch):
    loops = []
    # setup_event_loop, the signal's other receiver, would install a new event loop here
    monkeypatch.setattr(asyncio, "set_event_loop", loops.append)
    try:
        worker_process_init.send(sender=None)
        worker_process_init.send(sender=None)  # a second call changes nothing
    finally:
        for loop in loops:
            loop.close()

    assert stand_ins == ["configure_logging", "configure_sentry"]


@pytest.mark.usefixtures("logging_left_as_it_was")
def test_beat_configures_logging_and_sentry_once(celery_module, stand_ins, monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr(celery_module, "logger", logger)

    setup_logging.send(sender=None, loglevel=logging.INFO, logfile=None, format=CELERY_FORMAT, colorize=False)
    beat_init.send(sender=Sender())
    beat_init.send(sender=Sender())

    assert stand_ins == ["configure_logging", "configure_sentry"]
    # Quiet when all goes well: the one INFO line is beat_init's other receiver's (the broker)
    assert [call.args[0] for call in logger.info.call_args_list] == ["Celery %s broker: %s", "Celery %s broker: %s"]
    assert not logger.warning.called and not logger.error.called


def test_a_new_process_configures_itself_again(celery_module, stand_ins, monkeypatch):
    # A pool child is forked from the worker's main process: it inherits what the parent
    # recorded, under a process id of its own.
    monkeypatch.setattr(celery_module, "_logging_configured_in", os.getpid() + 1)
    monkeypatch.setattr(celery_module, "_sentry_configured_in", os.getpid() + 1)

    celery_module.configure_worker_process()
    celery_module.configure_worker_process()

    assert stand_ins == ["configure_logging", "configure_sentry"]


@pytest.mark.parametrize("broken", ["configure_logging", "configure_sentry"])
def test_a_failure_to_configure_is_logged_by_its_type_and_the_process_runs_on(
    celery_module, stand_ins, monkeypatch, caplog, broken
):
    module = sys.modules["core.logging" if broken == "configure_logging" else "core.sentry"]

    def failing(**options):
        stand_ins.append(f"{broken} (failed)")
        raise RuntimeError(SECRET_TEXT)

    monkeypatch.setattr(module, broken, failing)
    with caplog.at_level(logging.WARNING, logger="workers.celery_app"):
        celery_module.configure_worker_process()  # does not raise

    [warning] = lines_of(caplog)
    assert warning.levelno == logging.WARNING
    assert "RuntimeError" in warning.getMessage()
    assert SECRET_TEXT not in caplog.text
    assert warning.exc_info is None
    # The other one is configured all the same, once; the failed one is tried again next time
    celery_module.configure_worker_process()
    if broken == "configure_logging":
        assert stand_ins == ["configure_logging (failed)", "configure_sentry", "configure_logging (failed)"]
    else:
        assert stand_ins == ["configure_logging", "configure_sentry (failed)", "configure_sentry (failed)"]


def test_sentry_that_cannot_even_be_imported_does_not_stop_the_worker(celery_module, stand_ins, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "core.sentry", None)  # importing it raises ImportError

    with caplog.at_level(logging.WARNING, logger="workers.celery_app"):
        celery_module.configure_worker_process()

    assert stand_ins == ["configure_logging"]
    [warning] = lines_of(caplog)
    assert "Sentry" in warning.getMessage() and "ModuleNotFoundError" in warning.getMessage()


@pytest.mark.usefixtures("logging_left_as_it_was")
@pytest.mark.parametrize("dsn", [None, ""])
@pytest.mark.parametrize("receiver", ["configure_worker_process", "configure_beat"])
def test_without_a_sentry_dsn_sentry_is_not_started(celery_module, real_core, monkeypatch, dsn, receiver):
    real_core.settings.SENTRY_DSN = dsn
    starts = []
    monkeypatch.setattr(real_core.sentry.sentry_sdk, "init", lambda *args, **kwargs: starts.append(kwargs))

    getattr(celery_module, receiver)()

    assert starts == []


@pytest.mark.usefixtures("logging_left_as_it_was")
def test_with_a_sentry_dsn_sentry_is_started_once_per_process(celery_module, real_core, monkeypatch):
    real_core.settings.SENTRY_DSN = FAKE_DSN
    starts = []
    monkeypatch.setattr(real_core.sentry.sentry_sdk, "init", lambda *args, **kwargs: starts.append(kwargs))

    celery_module.configure_worker_process()
    celery_module.configure_worker_process()
    celery_module.configure_beat()

    [options] = starts
    assert options["dsn"] == FAKE_DSN
    # Without the SDK's Celery integration, which the SDK enables by itself unless it is disabled (BUG-942)
    assert "CeleryIntegration" not in {type(integration).__name__ for integration in options["integrations"]}
    assert options["disabled_integrations"] == [CeleryIntegration]
    # The app's logging is in force as well
    [handler] = logging.getLogger().handlers
    assert isinstance(handler.formatter, structlog.stdlib.ProcessorFormatter)


# =====================================================================
# task_failure: one ERROR line, with the task's name, its id and the exception's type
# =====================================================================


def test_a_failed_task_leaves_one_error_line_without_its_arguments_or_the_exceptions_text(celery_module, caplog):
    with caplog.at_level(logging.DEBUG):
        fail(ValueError(SECRET_TEXT))

    [line] = lines_of(caplog)
    assert line.levelno == logging.ERROR
    assert line.getMessage() == f"Celery task {TASK}[{TASK_ID}] failed: ValueError"
    assert line.exc_info is None  # a traceback ends with the exception's text
    for secret in SECRETS:
        assert secret not in caplog.text
        assert secret not in f"{line.msg} {line.args!r} {vars(line)!r}"


@pytest.mark.parametrize(
    ("exception", "type_name"),
    [
        (SoftTimeLimitExceeded(), "billiard.exceptions.SoftTimeLimitExceeded"),  # celery.exceptions re-exports it
        (TimeLimitExceeded(300), "billiard.exceptions.TimeLimitExceeded"),  # the worker's main process sends this one
        (KeyError(SECRET_TEXT), "KeyError"),
        (MerchantDataError(SECRET_TEXT), f"{MerchantDataError.__module__}.MerchantDataError"),
        # What Celery sends for an exception it could not pickle: the type it stands for
        (
            UnpickleableExceptionWrapper.from_exception(MerchantDataError(SECRET_TEXT)),
            f"{MerchantDataError.__module__}.MerchantDataError",
        ),
    ],
)
def test_the_line_names_the_exceptions_type(celery_module, caplog, exception, type_name):
    with caplog.at_level(logging.ERROR):
        fail(exception)

    [line] = lines_of(caplog)
    assert line.getMessage() == f"Celery task {TASK}[{TASK_ID}] failed: {type_name}"
    assert SECRET_TEXT not in caplog.text


def test_a_type_name_that_is_not_one_is_not_printed(celery_module, caplog):
    wrapper = UnpickleableExceptionWrapper("mod ule", f"Bad\n{SECRET_TEXT}", (), SECRET_TEXT)

    with caplog.at_level(logging.ERROR):
        fail(wrapper)

    [line] = lines_of(caplog)
    assert line.getMessage() == f"Celery task {TASK}[{TASK_ID}] failed: an exception of an unreadable type"
    assert SECRET_TEXT not in caplog.text


def test_one_task_and_type_make_one_template_and_the_id_is_its_argument(celery_module, caplog):
    other_id = "0f6c0d3e-0000-4000-8000-000000000001"
    with caplog.at_level(logging.ERROR):
        fail(ValueError("first"))
        fail(ValueError("second"), task_id=other_id)
        fail(KeyError("third"))
        fail(ValueError("fourth"), name="alerts.evaluate_configurations")

    first, second, other_type, other_task = lines_of(caplog)
    assert first.msg == second.msg == f"Celery task {TASK}[%s] failed: ValueError"
    assert (first.args, second.args) == ((TASK_ID,), (other_id,))
    assert other_type.msg == f"Celery task {TASK}[%s] failed: KeyError"
    assert other_task.msg == "Celery task alerts.evaluate_configurations[%s] failed: ValueError"


def test_a_percent_sign_in_a_task_name_does_not_break_the_line(celery_module, caplog):
    with caplog.at_level(logging.ERROR):
        fail(ValueError(SECRET_TEXT), name="odd%sname%d")

    [line] = lines_of(caplog)
    assert line.getMessage() == f"Celery task odd%sname%d[{TASK_ID}] failed: ValueError"


def test_the_line_is_logged_even_if_nothing_of_sentry_can_be_loaded(celery_module, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "core.sentry", None)  # importing it raises ImportError

    with caplog.at_level(logging.ERROR):
        fail(ValueError(SECRET_TEXT))

    [line] = lines_of(caplog)
    assert line.getMessage() == f"Celery task {TASK}[{TASK_ID}] failed: ValueError"


# =====================================================================
# What a pool child sends to Sentry: one event for each failure, with its frames (BUG-942)
# =====================================================================


def with_sentry_dsn(celery_module, monkeypatch, dsn):
    # The module's settings as a whole: undoing monkeypatch.setattr on an attribute of
    # conftest's MagicMock settings deletes that attribute for the rest of the run
    monkeypatch.setattr(celery_module, "settings", SimpleNamespace(SENTRY_DSN=dsn))


@pytest.fixture
def recorder(celery_module, real_core, monkeypatch):
    """
    What Sentry would be sent, once a test starts it the way a process of the worker does; every
    transaction is sampled. In this process another test may have started Sentry as the API does:
    the SDK then takes its Celery integration for installed, which a worker's process never has.
    """
    real_core.settings.SENTRY_DSN = FAKE_DSN
    real_core.settings.SENTRY_TRACES_SAMPLE_RATE = 1.0
    with_sentry_dsn(celery_module, monkeypatch, FAKE_DSN)
    recorder, real_init = Recorder({"dsn": FAKE_DSN}), sentry_sdk.init
    monkeypatch.setattr(sentry_sdk, "init", lambda **options: real_init(**options, transport=recorder))
    integrations = (
        sentry_sdk.integrations._installed_integrations,
        sentry_sdk.integrations._processed_integrations,
    )
    ignored = sentry_sdk.integrations.logging._IGNORED_LOGGERS
    installed, silent = ["celery" in names for names in integrations], set(ignored)
    for names in integrations:
        names.discard("celery")
    yield recorder
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(None)
    sentry_sdk.get_isolation_scope().clear()
    for names, before in zip(integrations, installed, strict=True):
        names.add("celery") if before else names.discard("celery")
    ignored.difference_update(set(getattr(real_core.sentry, "_SILENT_IN_CELERY", ())) - silent)


@pytest.fixture
def child(celery_module, recorder):
    """
    Runs a body as a task in a pool child: Celery's own tracer, built before the child starts Sentry,
    as the pool does it. The task has the secrets as arguments and in its message's headers.
    """

    def run(body, task_id=TASK_ID):
        app = Celery("t", broker=f"memory://broker-user:{SECRET_ARG}@", backend="cache+memory://", set_as_current=False)
        task = app.task(name=TASK, bind=True, shared=False)(body)  # shared, every other app would get it
        tracer = build_tracer(TASK, task, app=app)
        celery_module.configure_worker_process()
        assert sentry_sdk.get_client().transport is recorder, "the child did not start Sentry"
        request = {
            "id": task_id,
            "args": [SECRET_ARG],
            "kwargs": {"email": SECRET_KWARG},
            "headers": {"shop": SECRET_KWARG},
            "delivery_info": {"exchange": "", "routing_key": "sync"},
        }
        tracer(task_id, [SECRET_ARG], {"email": SECRET_KWARG}, request)
        return recorder.errors()

    return run


def exceptions_of(event) -> list[tuple]:
    """The exceptions of an event, the outermost last: (type, text, the functions of its frames)."""
    return [
        (each["type"], each["value"], [frame["function"] for frame in each["stacktrace"]["frames"]])
        for each in event["exception"]["values"]
    ]


def test_a_failed_task_is_one_event_with_its_frames_and_nothing_it_was_given(child, recorder):
    def read(shop):
        raise ValueError(f"{SECRET_TEXT}: {shop}")

    def sync(self, shop, email):
        read(shop)

    [event] = child(sync)

    assert exceptions_of(event) == [("ValueError", "", ["trace_task", "sync", "read"])]
    assert event["exception"]["values"][0]["mechanism"] == {"type": "celery", "handled": False}
    assert (event["level"], event["logger"], event["transaction"]) == ("error", "workers.celery_app", TASK)
    # One template for one task and type; the id is its argument
    assert event["logentry"] == {
        "message": f"Celery task {TASK}[%s] failed: ValueError",
        "formatted": f"Celery task {TASK}[{TASK_ID}] failed: ValueError",
        "params": [TASK_ID],
    }
    assert "celery-job" not in event["extra"]
    assert len(recorder.envelopes) == 1  # and no transaction
    for secret in (*SECRETS, "broker-user"):
        assert secret not in recorder.text()


def test_an_exception_and_the_one_it_came_from_keep_their_frames_and_lose_their_texts(child, recorder):
    def sync(self, shop, email):
        try:
            int(shop)
        except ValueError as error:
            raise MerchantDataError(f"{SECRET_TEXT} of {email}") from error

    [event] = child(sync)

    assert exceptions_of(event) == [
        ("ValueError", "", ["sync"]),
        ("MerchantDataError", "", ["trace_task", "sync"]),
    ]
    for secret in SECRETS:
        assert secret not in recorder.text()


def test_an_exception_that_cannot_be_pickled_is_told_as_it_was_raised(child):
    class Unpicklable(Exception):  # a class only this function knows: Celery hands on a stand-in
        pass

    def sync(self, shop, email):
        raise Unpicklable(shop)

    [event] = child(sync)

    assert exceptions_of(event) == [(Unpicklable.__qualname__, "", ["trace_task", "sync"])]


def ask_a_search_provider():
    """httpx says the whole address of a request that was refused. Celery can pickle only the parent of its class."""
    request = httpx.Request("GET", f"https://search.invalid/search?api_key={SECRET_ARG}")
    httpx.Response(401, request=request).raise_for_status()


def test_an_exception_that_cannot_be_pickled_is_an_issue_of_its_own_class(child):
    def sync(self, shop, email):
        ask_a_search_provider()

    [event] = child(sync)

    assert event["logentry"]["message"] == f"Celery task {TASK}[%s] failed: httpx.HTTPStatusError"
    assert exceptions_of(event) == [
        ("HTTPStatusError", "", ["trace_task", "sync", "ask_a_search_provider", "raise_for_status"])
    ]


def test_a_failure_outside_the_tasks_own_code_is_an_event_too(child):
    def sync(self, shop, email):
        return object()  # a result that the backend cannot store

    [event] = child(sync)

    [(name, text, frames)] = exceptions_of(event)[-1:]
    assert (name, text, frames[0]) == ("EncodeError", "", "trace_task")


def test_an_http_exception_a_task_ends_with_is_reported(child):
    """In the API a 404 is an answer, and no event."""

    def sync(self, shop, email):
        raise HTTPException(status_code=404, detail=SECRET_TEXT)

    [event] = child(sync)

    assert exceptions_of(event) == [("HTTPException", "", ["trace_task", "sync"])]
    assert SECRET_TEXT not in json.dumps(event)


def test_a_task_that_logs_the_exception_and_lets_it_out_makes_one_event(child):
    def sync(self, shop, email):
        try:
            raise RuntimeError("the store is closed")
        except RuntimeError:
            logging.getLogger("workers.tasks.sync_tasks").error("The sync of a store failed", exc_info=True)
            raise

    def sync_again(self, shop, email):
        int(shop)

    [event] = child(sync)

    assert event["logentry"]["message"] == "The sync of a store failed"
    assert exceptions_of(event) == [("RuntimeError", "the store is closed", ["sync"])]
    # Another exception is another event
    [_, other] = child(sync_again, task_id=OTHER_TASK_ID)
    assert exceptions_of(other) == [("ValueError", "", ["trace_task", "sync_again"])]


def retry(self, shop, email):
    raise self.retry(exc=ValueError(SECRET_TEXT), countdown=60)


def ignore(self, shop, email):
    raise Ignore


def reject(self, shop, email):
    raise Reject(SECRET_TEXT, requeue=False)


def stop_at_the_soft_time_limit(self, shop, email):
    try:
        raise SoftTimeLimitExceeded
    except SoftTimeLimitExceeded:
        return "the rest is for the next run"


@pytest.mark.parametrize("body", [retry, ignore, reject, stop_at_the_soft_time_limit])
def test_what_is_no_failure_makes_no_event(child, recorder, body):
    assert child(body) == []
    assert recorder.envelopes == []


def test_a_soft_time_limit_makes_one_issue_for_a_task_wherever_it_strikes(child):
    def read(self, shop, email):
        raise SoftTimeLimitExceeded

    def write(self, shop, email):
        raise SoftTimeLimitExceeded

    child(read)
    first, second = child(write, task_id=OTHER_TASK_ID)

    assert [exceptions_of(event)[0][2][-1] for event in (first, second)] == ["read", "write"]
    line = f"Celery task {TASK}[%s] failed: billiard.exceptions.SoftTimeLimitExceeded"
    assert first["fingerprint"] == second["fingerprint"] == [line]


def test_a_tasks_events_hold_nothing_of_the_tasks_before_it(child):
    steps = {TASK_ID: "a step of the first task", OTHER_TASK_ID: "a step of the second"}

    def sync(self, shop, email):
        sentry_sdk.add_breadcrumb(category="cache", message=steps[self.request.id])
        raise ValueError(shop)

    sentry_sdk.get_isolation_scope().clear()
    sentry_sdk.add_breadcrumb(category="cache", message="a step of the main process, before it forked")
    # Where the SDK notes a request and a Redis command
    sentry_sdk.get_current_scope().add_breadcrumb(category="httplib", message="a request before the first task")
    child(sync)
    first, second = child(sync, task_id=OTHER_TASK_ID)

    for event, task_id in ((first, TASK_ID), (second, OTHER_TASK_ID)):
        assert [crumb.get("message", crumb) for crumb in event["breadcrumbs"]["values"]] == [steps[task_id]]
    assert first["contexts"]["trace"]["trace_id"] != second["contexts"]["trace"]["trace_id"]


# =====================================================================
# Celery's own line about a task's end, without what a library's exception says (BUG-833)
# =====================================================================


def celerys_line(capsys) -> dict:
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    [line] = [line for line in lines if line["logger"] == "celery.app.trace"]
    assert SECRET_ARG not in json.dumps(lines)
    return line


def refused(self, shop, email):
    ask_a_search_provider()


def refused_and_told(self, shop, email):
    try:
        ask_a_search_provider()
    except httpx.HTTPStatusError as error:
        raise RuntimeError("The search failed") from error


def refused_and_repeated(self, shop, email):
    try:
        ask_a_search_provider()
    except httpx.HTTPStatusError as error:
        raise RuntimeError(f"The search failed: {error}") from error


@pytest.mark.parametrize(
    ("body", "told"),
    [
        (refused, "HTTPStatusError"),
        (refused_and_told, "RuntimeError: The search failed"),
        (refused_and_repeated, "RuntimeError: The search failed: [removed]"),
    ],
)
def test_celerys_line_about_a_failed_task_repeats_no_librarys_text(child, capsys, body, told):
    child(body)

    line = celerys_line(capsys)
    assert line["event"] == f"Task {TASK}[{TASK_ID}] raised unexpected: {told}"
    # The error as it was raised, with its frames and the one it came from
    assert "in ask_a_search_provider" in line["exception"] and "httpx.HTTPStatusError" in line["exception"]


def refused_and_tried_again(self, shop, email):
    try:
        ask_a_search_provider()
    except httpx.HTTPStatusError as error:
        raise self.retry(exc=error, countdown=60) from error


def tried_again_afterwards(self, shop, email):
    refusal = None
    try:
        ask_a_search_provider()
    except httpx.HTTPStatusError as error:
        refusal = error
    raise self.retry(exc=refusal, countdown=60)


def tried_again_for_a_reason_of_its_own(self, shop, email):
    try:
        ask_a_search_provider()
    except httpx.HTTPStatusError as error:
        raise self.retry(exc=Exception("Page 3 was empty"), countdown=60) from error


def tried_again_without_a_word(self, shop, email):
    try:
        ask_a_search_provider()
    except httpx.HTTPStatusError as error:
        raise self.retry(countdown=60) from error


@pytest.mark.parametrize(
    ("body", "told"),
    [
        (refused_and_tried_again, "Retry in 60s: HTTPStatusError"),
        (tried_again_afterwards, "Retry in 60s: HTTPStatusError"),
        (tried_again_for_a_reason_of_its_own, "Retry in 60s: Exception: Page 3 was empty"),
        (tried_again_without_a_word, "Retry in 60s"),
        (retry, f"Retry in 60s: ValueError: {SECRET_TEXT}"),  # Python's own errors say what our code told them
    ],
)
def test_celerys_line_about_a_task_that_is_tried_again_repeats_no_librarys_text(child, capsys, body, told):
    child(body)

    assert celerys_line(capsys)["event"] == f"Task {TASK}[{TASK_ID}] retry: {told}"


@pytest.mark.parametrize(
    ("reason", "told"),
    [
        ("Another worker has it", "Another worker has it"),
        (OperationalError(f"Error 61 connecting to redis://:{SECRET_ARG}@broker.invalid"), "OperationalError"),
    ],
    ids=["a text", "the broker is away"],
)
def test_celerys_line_about_a_rejected_task_says_why(child, capsys, reason, told):
    """Celery rejects a task whose retry it cannot send."""

    def give_back(self, shop, email):
        raise Reject(reason, requeue=False)

    child(give_back)

    assert celerys_line(capsys)["event"] == f"Task {TASK}[{TASK_ID}] reject requeue=False: {told}"


def test_an_overdue_task_is_told_by_the_class_that_was_raised(celery_module, child, monkeypatch):
    noted = []
    monkeypatch.setattr(celery_module.schedule_watch, "note_failure", lambda app, task, how: noted.append((task, how)))

    child(refused)

    assert noted == [(TASK, "httpx.HTTPStatusError")]


def test_an_error_that_cannot_be_described_is_told_by_its_type(child, real_core, monkeypatch, capsys):
    monkeypatch.delattr(real_core.sentry, "describe_exception")

    child(refused)

    assert celerys_line(capsys)["event"] == f"Task {TASK}[{TASK_ID}] raised unexpected: httpx.HTTPStatusError"


def test_celerys_line_about_a_task_that_succeeded_is_left_as_it_is(child, capsys):
    logging.getLogger("celery.app.trace").setLevel(logging.INFO)  # as it is when a worker builds its tracers

    def sync(self, shop, email):
        return "4 products"

    child(sync)

    line = celerys_line(capsys)["event"]
    assert line.startswith(f"Task {TASK}[{TASK_ID}] succeeded in ") and line.endswith("s: '4 products'")


# =====================================================================
# What the worker's main process sends: a hard time limit and a dead child, once each (BUG-942)
# =====================================================================

DIED = "Process %r pid:%r exited with %r"  # billiard's line about a pool child that ended by itself


@pytest.fixture
def main_process(celery_module, recorder):
    """The worker's main process, as it is when its pool starts."""
    celeryd_after_setup.send(sender="celery@worker", instance=None, conf=None)
    assert sentry_sdk.get_client().transport is recorder, "the worker's main process starts no Sentry"
    return recorder


def the_pool_logs_a_death(pid, status):
    billiard.pool.error(DIED, f"ForkPoolWorker-{pid}", pid, status, exc_info=0)


@pytest.mark.parametrize("status", ["signal 15 (SIGTERM)", "signal 9 (SIGKILL)"])
def test_a_task_stopped_at_its_hard_time_limit_is_one_event(main_process, status):
    # What Celery and billiard do then, in this order; the pool sends SIGKILL after a tenth of a second
    request = logging.getLogger("celery.worker.request")
    try:
        raise TimeLimitExceeded(300)
    except TimeLimitExceeded as limit:
        fail(limit)
        request.error("Task handler raised error: %r", limit, exc_info=True)
    request.error("Hard time limit (%ss) exceeded for %s[%s]", 300, TASK, TASK_ID)
    the_pool_logs_a_death(4242, status)

    [event] = main_process.errors()
    line = f"Celery task {TASK}[%s] failed: billiard.exceptions.TimeLimitExceeded"
    assert (event["logentry"]["message"], event["logentry"]["params"]) == (line, [TASK_ID])
    assert (event["transaction"], event["fingerprint"]) == (TASK, [line])
    assert [(each["type"], each["value"]) for each in event["exception"]["values"]] == [("TimeLimitExceeded", "")]

    # It took one death with it, not the next one
    the_pool_logs_a_death(4243, "signal 9 (SIGKILL)")
    assert len(main_process.errors()) == 2


def test_a_child_that_dies_while_it_runs_a_task_is_one_event_that_names_the_task(main_process, monkeypatch):
    class Request:  # what the worker keeps of a job that runs
        def __init__(self, name, task_id, worker_pid):
            self.name, self.id, self.worker_pid = name, task_id, worker_pid

    others, dead = Request("other", OTHER_TASK_ID, 4241), Request(TASK, TASK_ID, 4242)
    monkeypatch.setattr(celery.worker.state, "active_requests", {others, dead})

    the_pool_logs_a_death(4242, "signal 9 (SIGKILL)")
    try:
        raise WorkerLostError("Worker exited prematurely: signal 9 (SIGKILL) Job: 3.")
    except WorkerLostError as lost:
        logging.getLogger("celery.worker.request").error("Task handler raised error: %r", lost, exc_info=True)

    [event] = main_process.errors()
    assert event["logentry"]["message"] == f"{DIED} while it ran {TASK}[%s]"
    assert event["logentry"]["formatted"] == (
        f"Process 'ForkPoolWorker-4242' pid:4242 exited with 'signal 9 (SIGKILL)' while it ran {TASK}[{TASK_ID}]"
    )


def test_a_child_that_dies_without_a_task_is_one_event(main_process):
    the_pool_logs_a_death(4242, "signal 9 (SIGKILL)")

    [event] = main_process.errors()
    assert event["logentry"]["message"] == DIED


def test_a_memory_error_that_its_child_reported_is_no_second_event(main_process, caplog):
    line = "Pool callback raised exception: %r"
    billiard.pool.error(line, MemoryError("Process got: "), exc_info=1)
    assert main_process.errors() == []
    [record] = [record for record in caplog.records if record.name == "multiprocessing"]
    assert (record.levelname, record.getMessage()) == (
        "WARNING",
        "Pool callback raised exception: MemoryError('Process got: ')",
    )

    billiard.pool.error(line, RuntimeError("something else"), exc_info=1)
    assert len(main_process.errors()) == 1


def test_the_pools_lines_are_still_those_this_code_knows():
    source = inspect.getsource(billiard.pool)
    assert f"'{DIED}'" in source
    assert "'Pool callback raised exception: %r'" in source


@pytest.mark.parametrize(
    ("logger", "events"),
    [
        # Celery's and kombu's lines about a job hold its body and its headers, or the broker's address
        ("celery.worker.consumer.consumer", 0),
        ("celery.worker.strategy", 0),
        ("celery.worker.request", 0),
        ("celery.app.trace", 0),
        ("celery.backends.redis", 0),  # beat, once for each try, while Redis is away
        ("kombu.transport.redis", 0),
        ("kombu.transport.virtual.base", 0),
        # Errors of the worker and beat that nothing else tells
        ("celery.worker.worker", 1),
        ("celery.beat", 1),
        ("workers.tasks.sync_tasks", 1),
        ("services.integration.sync_service", 1),
    ],
)
def test_lines_that_hold_a_jobs_data_or_the_brokers_address_make_no_event(main_process, logger, events):
    logging.getLogger(logger).error("Received %r from %s", {"args": [SECRET_ARG]}, "redis://user:password@redis")

    assert len(main_process.errors()) == events


@pytest.mark.parametrize("dsn", [None, ""])
def test_without_a_sentry_dsn_the_main_process_is_as_it_was(celery_module, stand_ins, monkeypatch, dsn):
    with_sentry_dsn(celery_module, monkeypatch, dsn)
    flushes = []
    monkeypatch.setattr(sentry_sdk, "flush", lambda: flushes.append("flush"))
    before = list(billiard_util.get_logger().filters)

    celeryd_after_setup.send(sender="celery@worker", instance=None, conf=None)
    worker_before_create_process.send(sender=None)

    assert stand_ins == [] and flushes == []
    assert billiard_util.get_logger().filters == before


def test_the_main_process_starts_sentry_once_and_each_child_for_itself(celery_module, stand_ins, monkeypatch):
    with_sentry_dsn(celery_module, monkeypatch, FAKE_DSN)

    celeryd_after_setup.send(sender="celery@worker", instance=None, conf=None)
    celeryd_after_setup.send(sender="celery@worker", instance=None, conf=None)
    assert stand_ins == ["configure_sentry"]

    parent = os.getpid()
    monkeypatch.setattr(os, "getpid", lambda: parent + 1)  # in a child, which inherits what the parent noted
    celery_module.configure_worker_process()
    assert stand_ins == ["configure_sentry", "configure_logging", "configure_sentry"]


@pytest.mark.parametrize("signal", [worker_before_create_process, worker_process_shutdown])
def test_the_events_that_wait_are_sent_before_a_fork_and_before_a_child_ends(celery_module, monkeypatch, signal):
    flushes = []

    def flush():
        flushes.append("flush")
        raise RuntimeError(SECRET_TEXT)  # does not reach the pool

    monkeypatch.setattr(sentry_sdk, "flush", flush)
    monkeypatch.setattr(celery_module, "_sentry_configured_in", os.getpid() + 1)  # not this process's own
    signal.send(sender=None, pid=4242, exitcode=0)
    assert flushes == []

    monkeypatch.setattr(celery_module, "_sentry_configured_in", os.getpid())
    signal.send(sender=None, pid=4242, exitcode=0)
    assert flushes == ["flush"]


def test_a_pool_child_has_more_than_celerys_4_seconds_to_come_up(celery_module):
    # What is left of starting Sentry in a child still took a few seconds on a machine under
    # heavy load (2026-12-21: children killed at 4 s with a SENTRY_DSN, none without one)
    assert celery_module.celery_app.conf.worker_proc_alive_timeout == 30.0


# =====================================================================
# task_prerun / task_postrun: while a task runs, its lines carry its id as their correlation_id
# =====================================================================


def run_task(task_id, during):
    """What Celery sends around a task's run, in the process that runs it."""
    task = Sender(TASK)
    task_prerun.send(sender=task, task_id=task_id, task=task, args=(SECRET_ARG,), kwargs={"email": SECRET_KWARG})
    try:
        during()
    finally:
        task_postrun.send(
            sender=task,
            task_id=task_id,
            task=task,
            args=(SECRET_ARG,),
            kwargs={"email": SECRET_KWARG},
            retval=None,
            state="SUCCESS",
        )


def test_a_tasks_lines_carry_its_id_and_the_process_gets_its_own_back(celery_module, real_core):
    core_logging = real_core.logging
    core_logging.set_correlation_id("the-process-id")  # generated at the process's first line
    seen = []

    run_task(TASK_ID, lambda: seen.append(core_logging.get_correlation_id()))
    run_task(OTHER_TASK_ID, lambda: seen.append(core_logging.get_correlation_id()))

    assert seen == [TASK_ID, OTHER_TASK_ID]
    assert core_logging.get_correlation_id() == "the-process-id"
    assert celery_module._correlation_tokens == {}


def test_a_task_run_inside_a_task_gives_the_outer_one_its_id_back(celery_module, real_core):
    core_logging = real_core.logging
    seen = []

    def outer():
        run_task(OTHER_TASK_ID, lambda: seen.append(core_logging.get_correlation_id()))
        seen.append(core_logging.get_correlation_id())

    run_task(TASK_ID, outer)

    assert seen == [OTHER_TASK_ID, TASK_ID]


def test_the_failure_line_of_a_task_carries_the_tasks_id(celery_module, real_core, capsys):
    real_core.logging.configure_logging()  # JSON on stdout, as in the worker

    run_task(TASK_ID, lambda: fail(ValueError(SECRET_TEXT)))

    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    [line] = [line for line in lines if line["logger"] == "workers.celery_app"]
    assert line["event"] == f"Celery task {TASK}[{TASK_ID}] failed: ValueError"
    assert line["correlation_id"] == TASK_ID


def test_without_the_apps_logging_a_task_runs_all_the_same(celery_module, monkeypatch):
    monkeypatch.setitem(sys.modules, "core.logging", None)  # importing it raises ImportError

    celery_module.correlate_lines_with_the_task(sender=Sender(TASK), task_id=TASK_ID)  # does not raise
    celery_module.end_the_tasks_correlation(sender=Sender(TASK), task_id=TASK_ID)  # nor does this

    assert celery_module._correlation_tokens == {}


def test_the_end_of_a_task_whose_start_was_not_seen_changes_nothing(celery_module, real_core):
    real_core.logging.set_correlation_id("the-process-id")

    celery_module.end_the_tasks_correlation(sender=Sender(TASK), task_id=TASK_ID)
    celery_module.correlate_lines_with_the_task(sender=Sender(TASK), task_id=None)

    assert real_core.logging.get_correlation_id() == "the-process-id"
    assert celery_module._correlation_tokens == {}
