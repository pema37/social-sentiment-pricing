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
    integration makes one issue per task and type of exception.

Two more (2026-12-21, after review):

  * worker_before_create_process: with a SENTRY_DSN, the worker's main process imports what
    sentry_sdk.init() imports (its integrations and the libraries they hook) before it forks
    a pool child, without starting Sentry. A child runs worker_process_init before it tells
    the pool it is up, and the event-loop pool kills a child that has not done so within
    worker_proc_alive_timeout (Celery's default: 4 s): importing all that in each child took
    2 to 20 s on a loaded machine, and replacement children were killed and forked again.
    What is left still took a few seconds under heavy load: the timeout is now 30 s;
  * task_prerun / task_postrun: while a task runs, its id is the correlation_id of its lines
    (a process's own id was generated once and inherited by every pool child).

Nothing is sent to Sentry: sentry_sdk.init is replaced by a recorder, or given a transport
that only records. core/logging.py and core/sentry.py are loaded from their files on
conftest's mocked settings (as tests/test_r3b_sentry_scrubbing.py loads them), or replaced
by stand-ins that count their calls. Only the receivers of the copy of workers.celery_app in
sys.modules run (hide_the_receivers_of_other_copies).
"""

import asyncio
import importlib
import importlib.util
import json
import logging
import os
import sys
import types
import weakref
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import celery.app.trace
import celery.signals
import kombu.utils.encoding
import pytest
import sentry_sdk
import sentry_sdk.integrations
import structlog
from billiard import util as billiard_util
from billiard.exceptions import TimeLimitExceeded
from celery.app.log import Logging
from celery.exceptions import SoftTimeLimitExceeded
from celery.signals import (
    beat_init,
    setup_logging,
    task_failure,
    task_postrun,
    task_prerun,
    worker_before_create_process,
    worker_process_init,
)
from celery.utils.dispatch import Signal
from celery.utils.log import ColorFormatter
from celery.utils.serialization import UnpickleableExceptionWrapper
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
    monkeypatch.setattr(module, "_sentry_imported_in", None, raising=False)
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
    core_sentry.configure_sentry = lambda: calls.append("configure_sentry")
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
        (worker_before_create_process, celery_module.import_sentry_before_forking),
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

    def failing():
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
    assert "CeleryIntegration" in {type(integration).__name__ for integration in options["integrations"]}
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


@pytest.mark.usefixtures("logging_left_as_it_was")
def test_sentry_gets_the_failure_without_the_arguments_or_the_exceptions_text(celery_module, real_core, monkeypatch):
    real_core.settings.SENTRY_DSN = FAKE_DSN
    recorder = Recorder({"dsn": FAKE_DSN})
    real_init = sentry_sdk.init

    def init(*args, **kwargs):
        kwargs["transport"] = recorder  # every other option as core.sentry passes it
        return real_init(*args, **kwargs)

    monkeypatch.setattr(sentry_sdk, "init", init)
    try:
        celery_module.configure_worker_process()
        assert sentry_sdk.get_client().transport is recorder, "configure_sentry() did not start the SDK"
        fail(ValueError(SECRET_TEXT))
        fail(ValueError(SECRET_TEXT), task_id="0f6c0d3e-0000-4000-8000-000000000001")
    finally:
        sentry_sdk.get_client().close()
        sentry_sdk.get_global_scope().set_client(None)

    first, second = recorder.errors()
    assert (first["level"], first["logger"]) == ("error", "workers.celery_app")
    # One template for one task and type: Sentry groups the two as one issue
    assert first["logentry"]["message"] == second["logentry"]["message"] == f"Celery task {TASK}[%s] failed: ValueError"
    assert first["logentry"]["formatted"] == f"Celery task {TASK}[{TASK_ID}] failed: ValueError"
    assert "exception" not in first
    text = recorder.text()
    for secret in SECRETS:
        assert secret not in text


# =====================================================================
# worker_before_create_process: what sentry_sdk.init() imports, imported before the pool forks
# =====================================================================
# A pool child runs worker_process_init (configure_sentry() among it) before it tells the pool
# it is up, and the event-loop pool (a Redis broker) kills a child that has not done so within
# worker_proc_alive_timeout, 4 s. sentry_sdk.init() imports its integrations and the libraries
# they hook (openai, google-genai, asyncpg ...): 2 to 20 s in each child on a loaded machine.
# The worker's main process imports them once, before it forks, and starts no Sentry.


@pytest.fixture
def integration_imports(monkeypatch):
    """Sentry's iterator over its default integrations, replaced by one that imports nothing and records its calls."""
    calls = []

    def iter_default_integrations(with_auto_enabling_integrations):
        calls.append(with_auto_enabling_integrations)
        return iter(())

    monkeypatch.setattr(sentry_sdk.integrations, "iter_default_integrations", iter_default_integrations)
    return calls


def with_sentry_dsn(celery_module, monkeypatch, dsn):
    # The module's settings as a whole: undoing monkeypatch.setattr on an attribute of
    # conftest's MagicMock settings deletes that attribute for the rest of the run
    monkeypatch.setattr(celery_module, "settings", SimpleNamespace(SENTRY_DSN=dsn))


def test_before_forking_a_pool_child_the_main_process_imports_sentrys_integrations_once(
    celery_module, stand_ins, integration_imports, monkeypatch
):
    with_sentry_dsn(celery_module, monkeypatch, FAKE_DSN)
    starts = []
    monkeypatch.setattr(sentry_sdk, "init", lambda *args, **kwargs: starts.append(kwargs))
    tracer_builder = celery.app.trace.build_tracer

    worker_before_create_process.send(sender=None)  # before the first pool child
    worker_before_create_process.send(sender=None)  # before the next ones, and each replacement

    # Every integration sentry_sdk.init() imports, the auto-enabling ones included, once
    assert integration_imports == [True]
    # No Sentry in the main process: Sentry's Celery integration would otherwise wrap the
    # tracers the children build, and put each task's arguments on every event
    assert starts == [] and stand_ins == []
    assert celery.app.trace.build_tracer is tracer_builder


@pytest.mark.parametrize("dsn", [None, ""])
def test_without_a_sentry_dsn_nothing_is_imported_for_sentry(celery_module, integration_imports, monkeypatch, dsn):
    with_sentry_dsn(celery_module, monkeypatch, dsn)

    worker_before_create_process.send(sender=None)

    assert integration_imports == []


def test_a_failure_to_import_sentrys_integrations_is_logged_by_its_type_and_the_pool_starts(
    celery_module, monkeypatch, caplog
):
    with_sentry_dsn(celery_module, monkeypatch, FAKE_DSN)
    calls = []

    def iter_default_integrations(with_auto_enabling_integrations):  # a library that breaks on import
        calls.append(with_auto_enabling_integrations)
        yield object
        raise RuntimeError(SECRET_TEXT)

    monkeypatch.setattr(sentry_sdk.integrations, "iter_default_integrations", iter_default_integrations)
    with caplog.at_level(logging.WARNING, logger="workers.celery_app"):
        celery_module.import_sentry_before_forking()  # does not raise
        celery_module.import_sentry_before_forking()  # and is not tried again: each child imports them itself

    [warning] = lines_of(caplog)
    assert warning.levelno == logging.WARNING
    assert "RuntimeError" in warning.getMessage()
    assert SECRET_TEXT not in caplog.text
    assert warning.exc_info is None
    assert calls == [True]


def test_the_main_process_imports_what_sentry_sdk_init_would_import(celery_module, monkeypatch, caplog):
    with_sentry_dsn(celery_module, monkeypatch, FAKE_DSN)
    starts = []
    monkeypatch.setattr(sentry_sdk, "init", lambda *args, **kwargs: starts.append(kwargs))
    sentrys_own = sentry_sdk.integrations.iter_default_integrations
    imported = []

    def iter_default_integrations(with_auto_enabling_integrations):
        for integration in sentrys_own(with_auto_enabling_integrations):  # it imports each module for real
            imported.append(integration.identifier)
            yield integration

    monkeypatch.setattr(sentry_sdk.integrations, "iter_default_integrations", iter_default_integrations)
    with caplog.at_level(logging.DEBUG, logger="workers.celery_app"):
        worker_before_create_process.send(sender=None)

    assert not lines_of(caplog), "the integrations were not all imported"
    assert starts == []
    # All that sentry_sdk.init() sets up with core.sentry's options (the defaults: auto-enabling ones included)
    assert imported == [integration.identifier for integration in sentrys_own(True)]
    assert {"celery", "openai", "asyncpg", "starlette"} <= set(imported)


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
