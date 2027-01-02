"""
FILE: backend/workers/celery_app.py
FULL REPLACE

Patch history:
  PATCHED (2025-01-07): Added sync_verification_tasks
  PATCHED (2026-02-17): Added outcome_measurement_tasks
  PATCHED (2026-02-18): Phase 5 IE tasks
  PATCHED (2026-03-13): check-integration-health beat entry
  PATCHED (2026-03-28a): Dedicated sync/sentiment queues + TASK_ROUTES. Concurrency 4.
  PATCHED (2026-03-28b): visibility_timeout=43200, broker_transport_options,
                         max_tasks_per_child, broker_pool_limit, without-gossip flags.
  PATCHED (2026-03-29): [NEW] setup_event_loop via worker_process_init — persistent
                         asyncio event loop per prefork worker. Eliminates GC churn
                         from asyncio.run() and enables httpx connection pool reuse.
                        [FIXED] result_expires=86400 (was 3600). Chord callbacks
                         silently never fire when chunk results expire before the
                         callback reads them. 24h is safe for this workload.
                        [ADDED] sync_integration_products_complete to TASK_ROUTES.
  PATCHED (2026-12-11): REDIS_URL from core.config's settings (BUG-008).
                        [ADDED] sync_tasks.mark_sync_failed to TASK_ROUTES (what the
                         product sync chord's errback queues).
  PATCHED (2026-12-11, round 2b):
                        [ADDED] apply-stuck-recommendations beat entry, every 15 minutes
                         (pricing-r3-7: the task existed, nothing ran it).
                        [ADDED] a worker and beat log their broker's transport, host and
                         port once they start (workers-r2-3: REDIS_URL now also comes from
                         backend/.env, so a local worker can join another environment's
                         broker). Never the password, the user name or the URL.
  PATCHED (2026-12-16): [ADDED] workers.tasks.alert_tasks and the evaluate-alerts beat
                         entry, every 5 minutes (BUG-390: nothing created alerts).
  PATCHED (2026-12-21): [ADDED] the app's logging and Sentry in the worker and beat (review
                         B2: only main.py configured them). Receivers for setup_logging,
                         worker_process_init and beat_init, and one ERROR line per failed task
                         (task_failure) with its name, id and exception type.
                        [FIXED] with a SENTRY_DSN, pool children took seconds to start Sentry and
                         the event-loop pool killed them (worker_proc_alive_timeout): the main
                         process imports Sentry's integrations before it forks
                         (worker_before_create_process), without starting Sentry, and a child
                         has 30 s to come up instead of 4.
                        [ADDED] while a task runs, its id is its lines' correlation_id
                         (task_prerun / task_postrun).
  PATCHED (2026-12-23): [FIXED] the worker took no job again once its Redis had restarted or moved
                         (staging, 2026-09-05): kombu 5.7.0 (requirements.txt), a time limit on
                         every connection to Redis, no limit on the tries to reach it again, one
                         read of the queues at a time (BrokerChannel), and --without-gossip
                         --without-mingle in start.sh too.
                        [ADDED] every beat entry has options.expires, a little less than the time
                         to its next run: the jobs of an outage do not all run after it.
                        [ADDED] the worker leaves a mark in Redis when it takes a job, and beat when
                         it sends one (workers/heartbeat.py), and workers/supervisor.py starts the
                         one that ends, or whose mark stands still, again (BUG-939).
  PATCHED (2026-12-29): [FIXED] a failed task's event in Sentry has the exception with its stack trace,
                         and the worker's main process starts Sentry as well, before it forks: a
                         task stopped at its hard time limit and a pool child that died are
                         reported (BUG-942).
                        [ADDED] beat reports a scheduled task that has missed two runs in a row
                         (workers/schedule_watch.py, BUG-940).
                        [FIXED] Celery's own line about a task that failed or is tried again repeats no
                         library's text any more, and names the error that was raised, not the parent
                         class Celery puts in the place of one it cannot pickle (BUG-833).
  PATCHED (2026-12-30): [FIXED] a worker that had once lost Redis while jobs ran did not end at the next
                         deploy, and what ran then came back 12 hours later (ForgetLostJobs, BUG-1066).
  PATCHED (2026-12-31): [ADDED] workers.tasks.competitor_tasks and the read-competitor-prices beat
                         entry, every 10 minutes (BUG-1146: nothing read a competitor's page by itself).

DEPLOY COMMANDS (what workers/supervisor.py, which start.sh starts, runs in the container next to the API):

  # Worker (all queues)
  celery -A workers.celery_app worker \\
    --loglevel=info \\
    --concurrency=4 \\
    --without-gossip --without-mingle \\
    -Q sync,sentiment,celery

  # Beat (never run more than one)
  celery -A workers.celery_app beat --loglevel=info

  Since 2026-12-21 the worker and beat log with the app's configuration (core/logging.py):
  LOG_LEVEL sets the level and the lines go to stdout. --loglevel and --logfile no longer
  apply to them, although Celery's start-up banner still shows them.
"""

import asyncio
import contextlib
import logging
import os
import re
import sys
from contextvars import Token
from urllib.parse import urlsplit

from celery import Celery, bootsteps
from celery.exceptions import Reject, Retry, TimeLimitExceeded
from celery.schedules import crontab
from celery.signals import (
    after_task_publish,
    beat_init,
    celeryd_after_setup,
    setup_logging,
    task_failure,
    task_postrun,
    task_prerun,
    task_success,
    worker_before_create_process,
    worker_process_init,
    worker_process_shutdown,
)
from celery.utils.log import get_multiprocessing_logger
from celery.utils.serialization import UnpickleableExceptionWrapper
from kombu import Exchange, Queue
from kombu.transport import redis as redis_transport
from structlog.contextvars import bind_contextvars

from core.config import settings
from workers import heartbeat, schedule_watch

logger = logging.getLogger(__name__)

# BUG-008 (2026-12-11): through the settings, like the API, which ignore an empty variable
# and also read backend/.env (os.getenv did neither). Every task module this app includes
# imports core.config already. The CELERY_* time limits below come from the settings too.
REDIS_URL = settings.REDIS_URL


# ---------------------------------------------------------------------------
# Where the broker is, logged once a worker or beat starts (workers-r2-3)
# ---------------------------------------------------------------------------
# REDIS_URL comes from the settings, which also read backend/.env: a worker or beat started
# from backend/ on a machine whose .env holds another environment's settings joins that
# environment's broker. The log line names the broker's transport, host and port, never
# its user name, password, database or query. It reads conf.broker_url, the broker Celery
# connects to: Celery takes a CELERY_BROKER_URL environment variable (docker-compose.yml sets
# one) before the broker_url configured here.
def broker_location(url: str | None) -> str:
    """'<transport> at <host>:<port>' for a broker URL, without its credentials, path or query."""
    if not url:
        return "no broker URL"
    try:
        parts = urlsplit(str(url))
        host, port = parts.hostname, parts.port
    except ValueError:
        return "an unreadable broker URL"
    transport = parts.scheme or "unknown transport"
    if not host:
        return f"{transport} (no host)"
    if ":" in host:
        host = f"[{host}]"  # an IPv6 address
    return f"{transport} at {host}:{port}" if port is not None else f"{transport} at {host} (default port)"


def name_this_process(component: str) -> None:
    """
    The API, the worker and beat write to one log: from here on, `component` is on every line of
    this process, Celery's own lines included (core/logging.py adds structlog's context), and on
    those of the pool children it forks. A thread started without a copy of this context has none.
    """
    bind_contextvars(component=component)


def _log_broker_location(role: str) -> None:
    logger.info("Celery %s broker: %s", role, broker_location(celery_app.conf.broker_url))


@celeryd_after_setup.connect
def log_worker_broker(**kwargs):
    """A worker, once Celery has set up its logging (celeryd_init comes before that)."""
    name_this_process("worker")
    _log_broker_location("worker")


@beat_init.connect
def log_beat_broker(**kwargs):
    """Beat, once its service starts."""
    name_this_process("beat")
    _log_broker_location("beat")


# ---------------------------------------------------------------------------
# The app's logging and Sentry in the worker and beat (review B2, 2026-12-21)
# ---------------------------------------------------------------------------
# main.py configures logging and Sentry in the API's process only. Until 2026-12-21 the worker
# and beat logged in Celery's own text format, on stderr, reported no error to Sentry, and a
# failed task left no line of the app's own. Now:
#   * setup_logging: with a receiver, Celery sets up no logging of its own (its handler and
#     format on the root logger) in the worker's main process and in beat; the receiver
#     applies the app's. Celery's own lines (a task received, succeeded, failed) keep coming,
#     in the app's format, on stdout, without what a library's exception says
#     (tell_the_error_by_the_rule). LOG_LEVEL sets the level, not --loglevel; the lines go to
#     stdout whatever --logfile says; and print() output is no longer turned into log lines.
#   * worker_process_init (each pool child, where the tasks run) and beat_init: the app's
#     logging and core.sentry.configure_sentry(), which starts Sentry only with a SENTRY_DSN,
#     as in the API, but without the SDK's Celery integration (core/sentry.py says why).
#   * celeryd_after_setup: with a SENTRY_DSN, Sentry in the worker's main process as well, before
#     it forks (start_sentry_before_the_pool, BUG-942).
#   * task_failure: one ERROR line per failed task (log_task_failure). It makes the failure's one
#     event in Sentry, with the exception's frames.
# A process is configured once: a second call in it changes nothing (a pool child, forked from
# the main process, is a process of its own). No receiver raises: a failure is logged by its
# type, and the worker or beat runs on without what failed.
_logging_configured_in: int | None = None  # the id of the process whose logging is the app's
_sentry_configured_in: int | None = None  # the id of the process that has run configure_sentry()

_PLAIN_FORMAT = "[%(asctime)s: %(levelname)s/%(processName)s] %(message)s"  # Celery's default


def configure_app_logging(fallback_level: int | str | None = None, fallback_format: str | None = None) -> None:
    """
    core.logging.configure_logging(), once in this process, and the pool's error lines passed
    on to its handler. When it fails and leaves the root logger without a handler, a plain
    one in Celery's format (fallback_*: what Celery passes to setup_logging), so that the
    process still logs.
    """
    global _logging_configured_in
    if _logging_configured_in == os.getpid():
        return
    try:
        from core.logging import configure_logging

        configure_logging()
        _pass_pool_errors_on()
        logging.getLogger("celery.app.trace").addFilter(tell_the_error_by_the_rule)
    except Exception as error:
        if not logging.getLogger().handlers:
            try:
                logging.basicConfig(level=fallback_level or logging.INFO, format=fallback_format or _PLAIN_FORMAT)
            except Exception:  # a level or format this logging does not take
                logging.basicConfig(level=logging.INFO, format=_PLAIN_FORMAT)
        logger.warning("The app's logging could not be configured in this process (%s)", type(error).__name__)
        return
    _logging_configured_in = os.getpid()


def _pass_pool_errors_on() -> None:
    """
    billiard's pool reports a pool child that died ("Process 'ForkPoolWorker-1' pid:...
    exited with 'signal 9 (SIGKILL)'") on its "multiprocessing" logger, which does not
    propagate. Celery's own set-up gave that logger a handler at ERROR; without one such a
    line reaches only logging's last resort, bare. Its errors go to the app's handler instead.
    """
    pool_logger = get_multiprocessing_logger()
    if pool_logger is not None:
        pool_logger.setLevel(logging.ERROR)
        pool_logger.propagate = True


def configure_app_sentry() -> None:
    """core.sentry.configure_sentry(in_celery=True), once in this process: Sentry only with a SENTRY_DSN."""
    global _sentry_configured_in
    if _sentry_configured_in == os.getpid():
        return
    try:
        from core.sentry import configure_sentry

        configure_sentry(in_celery=True)
    except Exception as error:
        logger.warning("Sentry could not be configured in this process (%s)", type(error).__name__)
        return
    _sentry_configured_in = os.getpid()


@setup_logging.connect
def use_the_apps_logging(**kwargs):
    """The worker's main process and beat: the app's logging instead of Celery's own set-up."""
    configure_app_logging(fallback_level=kwargs.get("loglevel"), fallback_format=kwargs.get("format"))


@worker_process_init.connect
def configure_worker_process(**kwargs):
    """Each pool child, where the tasks run: the app's logging and Sentry."""
    name_this_process("worker")
    configure_app_logging()
    configure_app_sentry()


@beat_init.connect
def configure_beat(**kwargs):
    """Beat, once its service starts: the app's logging and Sentry."""
    configure_app_logging()
    configure_app_sentry()


# With a SENTRY_DSN the worker's main process starts Sentry before its pool forks the first child
# (BUG-942): only it learns that a task was stopped at its hard time limit, and that a child died.
# Each child then starts Sentry for itself (configure_worker_process), with a sender of its own, and
# before it tells the pool it is up. The event-loop pool (a Redis broker) kills a child that has not
# done so within worker_proc_alive_timeout (30 s, below), and sentry_sdk.init() imports its integrations
# and the libraries they hook (openai, google-genai with Pillow and websockets, asyncpg ...): 2 to 50 s
# in each child on a loaded machine (2026-12-21). A child of this main process inherits them.
@celeryd_after_setup.connect
def start_sentry_before_the_pool(**kwargs):
    """The worker's main process, before its pool starts."""
    if not settings.SENTRY_DSN:
        return
    configure_app_sentry()
    pool_logger = get_multiprocessing_logger()
    if pool_logger is not None:
        pool_logger.addFilter(tell_a_dead_process_once)


@worker_before_create_process.connect
@worker_process_shutdown.connect
def send_the_waiting_events(**kwargs):
    """
    Before the main process forks a child, and at a child's end. The pool replaces a child that died at
    once, while Sentry's thread sends the event about it: a lock that thread holds at the fork stays
    locked in the new child. And a child ends without Python's clean-up. At most 2 s (the SDK's limit).
    """
    if _sentry_configured_in == os.getpid():
        with contextlib.suppress(Exception):
            import sentry_sdk

            sentry_sdk.flush()


@task_prerun.connect
def begin_a_new_sentry_scope(**kwargs):
    """A task's events hold what it did itself, not what the tasks before it or the main process did."""
    if _sentry_configured_in == os.getpid():
        with contextlib.suppress(Exception):
            import sentry_sdk

            sentry_sdk.get_current_scope().clear()  # the SDK notes requests and Redis commands there
            scope = sentry_sdk.get_isolation_scope()
            scope.clear()
            scope.set_new_propagation_context()  # a trace of its own: without one, all share the process's


_kills_told = 0  # processes the pool kills for a hard time limit, whose end it has not logged yet


def tell_a_dead_process_once(record: logging.LogRecord) -> bool:
    """
    A filter for the pool's logger that lets every line through. Sentry makes an event of an ERROR line:
    the one about a pool child that died gets the name and the id of the task it ran, and a line about
    what log_task_failure has reported becomes a WARNING: the end of a child killed for a hard time
    limit, and the MemoryError of a task, which its child reported.
    """
    global _kills_told
    with contextlib.suppress(Exception):
        told = False
        if record.msg == "Process %r pid:%r exited with %r":
            from celery.worker.state import active_requests

            running = [request for request in list(active_requests) if request.worker_pid == record.args[1]]
            if running:
                record.msg += f" while it ran {running[0].name.replace('%', '%%')}[%s]"
                record.args += (running[0].id,)
            elif _kills_told:
                _kills_told -= 1
                told = True
        elif record.msg == "Pool callback raised exception: %r":
            told = isinstance(record.args[0], MemoryError)
        if told:
            record.levelno, record.levelname = logging.WARNING, "WARNING"
    return True


# A type's name as code writes it: dotted identifiers ("<locals>" in the name of a class
# defined in a function). Anything else is not printed.
_TYPE_NAME = re.compile(r"[A-Za-z_][\w.<>]{0,199}")


def exception_type_name(exception: BaseException | None) -> str:
    """'ValueError', 'sqlalchemy.exc.OperationalError': the exception's type, never its text."""
    if isinstance(exception, UnpickleableExceptionWrapper):  # Celery's stand-in for one it could not pickle
        module, name = exception.exc_module, exception.exc_cls_name
    else:
        module, name = type(exception).__module__, type(exception).__qualname__
    if isinstance(module, str) and module and module != "builtins":
        name = f"{module}.{name}"
    if isinstance(name, str) and _TYPE_NAME.fullmatch(name):
        return name
    return "an exception of an unreadable type"


def as_it_was_raised(exception: BaseException | None, raised: BaseException | None) -> BaseException | None:
    """
    `raised`, if `exception` is what Celery puts in its place because it cannot pickle it: its nearest
    parent class that it can, or a wrapper, both without the errors it came from.
    """
    in_its_place = isinstance(exception, UnpickleableExceptionWrapper) or isinstance(raised, type(exception))
    return raised if raised is not None and in_its_place else exception


def tell_the_error_by_the_rule(record: logging.LogRecord) -> bool:
    """
    A filter for the logger of Celery's lines about a task's end ("Task x[id] raised unexpected: ...",
    "Task x[id] retry: Retry in 60s: ...") that lets every line through. They repeat what the exception
    says, and a library's can hold a statement with its values or an address with its key: only what
    core.sentry.describe_exception() tells of it stays (BUG-833). A line with a traceback gets the error
    as it was raised.
    """
    context, raised = record.args, sys.exc_info()[1]
    if not isinstance(context, dict) or "exc" not in context or raised is None:
        return True
    told = exception_type_name(raised)
    with contextlib.suppress(Exception):
        from core.sentry import describe_exception

        if isinstance(raised, Retry):
            # The error retry() was given, which its args hold as it was: .exc can be a stand-in for it
            error = next((each for each in raised.args[1:] if isinstance(each, BaseException)), raised.exc)
            told = f"Retry {raised.humanize()}"
            told += f": {describe_exception(error)}" if error is not None else ""
        elif isinstance(raised, Reject):
            reason = raised.reason
            told = describe_exception(reason) if isinstance(reason, BaseException) else reason
            told = f"reject requeue={raised.requeue}: {told}"
        else:
            told = describe_exception(raised)
    record.args = {**context, "exc": told}
    if record.exc_info:
        record.exc_info = (type(raised), raised, raised.__traceback__)
    return True


@task_failure.connect
def log_task_failure(sender=None, task_id=None, exception=None, **kwargs):
    """
    One ERROR line per failed task: its name, its id and the exception's type. Never the
    task's arguments or the exception's text (either can carry a merchant's data), so no
    traceback either. Celery sends task_failure from the pool child that ran the task, and
    from the worker's main process for a task stopped at its hard time limit.

    The task's name and the type are in the line's template and the id is its argument:
    Sentry's logging integration, which reports ERROR lines, groups lines by their template,
    so that each task and type of exception makes one issue. core.sentry.task_failure_event
    adds the exception, without its text, to the line's event.
    """
    global _kills_told
    task, line, arguments = "an unnamed task", "A Celery task failed (the failure could not be described)", ()
    with contextlib.suppress(Exception):
        exception = as_it_was_raised(exception, sys.exc_info()[1])
        task = str(getattr(sender, "name", None) or task)[:200]
        line = f"Celery task {task.replace('%', '%%')}[%s] failed: {exception_type_name(exception)}"
        arguments = (task_id,)
    if isinstance(exception, TimeLimitExceeded):
        _kills_told += 1
    with contextlib.ExitStack() as stack:
        with contextlib.suppress(Exception):
            from core.sentry import task_failure_event

            stack.enter_context(task_failure_event(task, exception))
        logger.error(line, *arguments)


# ---------------------------------------------------------------------------
# A task's id as its lines' correlation_id (2026-12-21)
# ---------------------------------------------------------------------------
# core/logging.py puts a correlation_id on every line: in the API, the request's id. Elsewhere
# it is generated at a process's first line and kept, and a pool child inherits its parent's
# through fork, so every worker line carried one id that correlated nothing. While a task runs
# (task_prerun to task_postrun, in the process that runs it), its id is the correlation_id of
# its lines, Celery's "succeeded" or "raised" line and log_task_failure's included; afterwards
# the one before it is back. The worker's main process ("received", a hard time limit) keeps
# its own: those lines name the task's id.
_correlation_tokens: dict[str, Token] = {}  # task id -> what restores the correlation_id it found


@task_prerun.connect
def correlate_lines_with_the_task(task_id=None, **kwargs):
    """Before a task runs: its id becomes the correlation_id. Never raises (its lines then keep the process's)."""
    if not task_id:
        return
    with contextlib.suppress(Exception):
        from core.logging import correlation_id_ctx

        _correlation_tokens[task_id] = correlation_id_ctx.set(str(task_id))


@task_postrun.connect
def end_the_tasks_correlation(task_id=None, **kwargs):
    """After the task: the correlation_id it found is back. Never raises."""
    token = _correlation_tokens.pop(task_id, None) if task_id else None
    if token is None:
        return
    with contextlib.suppress(Exception):
        from core.logging import correlation_id_ctx

        correlation_id_ctx.reset(token)


# ---------------------------------------------------------------------------
# The worker takes jobs, beat sends them: their marks in Redis (BUG-939, 2026-12-23)
# ---------------------------------------------------------------------------
# workers/heartbeat.py writes them, at most every 15 s, and never raises. workers/supervisor.py
# starts the one whose mark stands still again, and GET /health/detailed shows how old both are.
@celeryd_after_setup.connect
@worker_process_init.connect
def leave_marks_in_a_worker_process(**kwargs):
    """Each pool child, where the tasks run. The main process runs none, but notes those it stops (below)."""
    heartbeat.this_process_leaves(heartbeat.WORKER_MARK)


@beat_init.connect
def leave_marks_in_beat(**kwargs):
    heartbeat.this_process_leaves(heartbeat.BEAT_MARK)


@task_prerun.connect
@task_postrun.connect
def mark_a_job(**kwargs):
    """A job starts, or has ended."""
    heartbeat.leave(heartbeat.WORKER_MARK)


@after_task_publish.connect
def mark_a_sent_job(**kwargs):
    """This process has sent a job. (The API and the tasks do that too, and leave no mark.)"""
    heartbeat.leave(heartbeat.BEAT_MARK)


# ---------------------------------------------------------------------------
# Scheduled tasks that no longer succeed (BUG-940, 2026-12-29)
# ---------------------------------------------------------------------------
# workers/schedule_watch.py keeps what the worker notes here, and beat judges by it. Nothing of it raises.
@task_success.connect
def note_a_success(sender=None, **kwargs):
    """In the pool child that ran the task. Not sent for a retry, nor for Ignore or Reject."""
    schedule_watch.note_success(celery_app, getattr(sender, "name", None))


@task_failure.connect
def note_a_failure(sender=None, exception=None, **kwargs):
    """In the pool child, or in the main process for a task stopped at its hard time limit."""
    error = as_it_was_raised(exception, sys.exc_info()[1])
    schedule_watch.note_failure(celery_app, getattr(sender, "name", None), exception_type_name(error))


@after_task_publish.connect
def look_at_the_schedule(**kwargs):
    """Beat, once it has sent a job: at least every 5 minutes."""
    schedule_watch.look(celery_app)


# ---------------------------------------------------------------------------
# Persistent event loop per prefork worker
# ---------------------------------------------------------------------------
# asyncio.run() creates and destroys an event loop on every Celery task call.
# This breaks httpx/aiohttp connection pool reuse (new pool per task = no
# keepalive) and adds GC overhead. The fix: each worker PROCESS gets one
# persistent loop created at startup via worker_process_init. Every task
# module runs its coroutines through workers/event_loop.run_async, which
# picks up this loop as the current loop, never closes it, and replaces it
# only if it is missing or closed (since 2026-12-10; before that five task
# modules ran each task on a loop of their own and closed it: BUG-388).
# It is a new loop in each child: one inherited from the parent through fork
# would share the parent's selector.
# Thread-safety: each prefork process is memory-isolated — no shared state.
@worker_process_init.connect
def setup_event_loop(**kwargs):
    """Create one persistent asyncio event loop per prefork worker process."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)


# ---------------------------------------------------------------------------
# Queue definitions
# ---------------------------------------------------------------------------
TASK_QUEUES = (
    Queue("celery", Exchange("celery", type="direct"), routing_key="celery"),
    Queue("sync", Exchange("sync", type="direct"), routing_key="sync", queue_arguments={"x-max-priority": 10}),
    Queue("sentiment", Exchange("sentiment", type="direct"), routing_key="sentiment"),
)

TASK_ROUTES = {
    # Sync lane — all sync tasks routed to the dedicated sync queue
    "workers.tasks.sync_tasks.sync_integration_products": {"queue": "sync"},
    "workers.tasks.sync_tasks.sync_integration_products_chunk": {"queue": "sync"},
    "workers.tasks.sync_tasks.sync_integration_products_complete": {"queue": "sync"},
    "workers.tasks.sync_tasks.sync_integration_products_error": {"queue": "sync"},
    "workers.tasks.sync_tasks.mark_sync_failed": {"queue": "sync"},
    "workers.tasks.sync_tasks.fill_costs_from_store": {"queue": "sync"},
    # Sentiment / ingestion lane
    "ingestion.fetch_all_mentions": {"queue": "sentiment"},
    "ingestion.fetch_for_product": {"queue": "sentiment"},
    "ingestion.process_pending_mentions": {"queue": "sentiment"},
}


# ---------------------------------------------------------------------------
# One read of the queues at a time (2026-12-23)
# ---------------------------------------------------------------------------
# While all its processes are busy, a worker reads no queue. Before it reads again, redis-py tests
# the connection (health_check_interval, below) and, when nobody answers on it any more, opens
# another and reads on that one. kombu 5.7.0 does not know the new connection, and sends a second
# read (BRPOP) as soon as it does: each read takes a job off its list, the answers then come one
# behind, and one job was lost whenever Redis had vanished under a busy worker.
class BrokerChannel(redis_transport.Channel):
    """kombu's Redis channel, which reads on a new connection only once the worker's loop watches it."""

    def _brpop_start(self, timeout=None):
        connection = self.client.connection
        tested = connection._sock
        connection.check_health()
        if connection._sock is tested:
            super()._brpop_start(timeout)
        # else the loop's next round finds a connection it does not know, watches it, and reads then


redis_transport.Transport.Channel = BrokerChannel

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
celery_app = Celery(
    "ssp_workers",
    broker=REDIS_URL,
    backend=REDIS_URL,
    include=[
        "workers.tasks.ingestion_tasks",
        "workers.tasks.pricing_tasks",
        "workers.tasks.sync_verification_tasks",
        "workers.tasks.sync_tasks",
        "workers.tasks.webhook_tasks",
        "workers.tasks.outcome_measurement_tasks",
        "workers.tasks.benchmark_refresh_tasks",
        "workers.tasks.intelligence_tasks",
        "workers.tasks.audit_tasks",
        "workers.tasks.notification_tasks",
        "workers.tasks.alert_tasks",
        "workers.tasks.payment_tasks",
        "workers.tasks.competitor_tasks",
    ],
)

celery_app.conf.update(
    # --- Serialisation ---
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    # --- Timeouts ---
    task_time_limit=settings.CELERY_TASK_TIME_LIMIT,
    task_soft_time_limit=settings.CELERY_TASK_SOFT_TIME_LIMIT,
    # --- Worker reliability ---
    worker_max_tasks_per_child=1000,  # Recycle children to prevent memory leaks
    # A pool child that has not said it is up within this many seconds is killed and forked
    # again (Celery's default: 4). Each child starts the app's logging and Sentry first
    # (configure_worker_process): a few seconds on a busy machine even with Sentry's
    # integrations imported by the main process (2026-12-21).
    worker_proc_alive_timeout=30.0,
    worker_concurrency=4,
    worker_prefetch_multiplier=1,  # Fair scheduling with acks_late
    task_acks_late=True,  # Ack only after completion — safe requeue on crash
    task_reject_on_worker_lost=True,  # Requeue if worker is OOM-killed
    # On SIGQUIT (a deploy: workers/supervisor.py, with the times) a running job gets this long to end;
    # then it goes back to the queue, and so does one that waits for its countdown (BUG-993). Without a
    # running job the worker ends at once.
    worker_soft_shutdown_timeout=30.0,
    # --- Monitoring (Flower) without gossip overhead ---
    worker_send_task_events=True,
    task_send_sent_event=True,
    # --- Redis broker tuning ---
    # visibility_timeout MUST exceed longest possible task runtime.
    # Default 3600s: any task running > 1h with acks_late=True gets silently
    # redelivered → DUPLICATE EXECUTION. Set to 12h (43200s).
    # Rule: visibility_timeout > time_limit > soft_time_limit
    #
    # Every wait on a connection to Redis has an end (2026-12-23). Railway restarted staging's Redis
    # on 2026-09-05, and the worker took no job in the 42 days after. A host that moves or crashes
    # does not even close its connections: nobody answers on them any more. In seconds:
    #   socket_connect_timeout  to open a connection;
    #   socket_timeout          for an answer. Without it (kombu's default) a command on a dead
    #                           connection waits for ever, and the checks below never run;
    #   health_check_interval   a connection idle for longer is tested before it is used, and kombu
    #                           drops its read of the queues when the answer is this much overdue.
    # retry_on_timeout tries a command that failed once more, on a new connection. Without it an idle
    # worker lost the first job it took after Redis had vanished (the note that it has the job went to
    # a dead connection), and a job that had just ended ran again.
    broker_transport_options={
        "visibility_timeout": settings.CELERY_VISIBILITY_TIMEOUT,
        "socket_keepalive": True,
        "socket_connect_timeout": 5,
        "socket_timeout": 15,
        "health_check_interval": 25,
        "retry_on_timeout": True,
    },
    # Railway has strict Redis connection limits. None = NullPool on broker
    # (open+close per op). Trades tiny latency for predictable connection count.
    broker_pool_limit=None,
    # The worker, and beat before its first job, try to reach Redis for as long as it takes, every 30 s.
    # Celery's default is 100 tries: after 47 minutes without Redis the worker stopped for good.
    broker_connection_max_retries=None,
    # --- Result backend ---
    # CRITICAL FOR CHORDS: chunk results must exist when the callback reads them.
    # With retries + 4 workers, a chord can take > 1h. result_expires=3600 means
    # results expire before the callback fires → callback never fires → sync_status
    # stuck at "syncing" forever. 86400 = 24h, safe for this workload.
    # NEVER set result_expires=0 or None with chords.
    result_expires=86400,
    # The same limits for the results' connections. With Celery's 120 s for an answer, a task whose
    # first write (its "started" status) went to a dead connection failed before its body ran.
    # result_backend_always_retry stays off: its retries have no end by default, and the API reads
    # results in its event loop (GET /sentiment/tasks/{task_id}).
    redis_socket_keepalive=True,
    redis_socket_connect_timeout=5.0,
    redis_socket_timeout=15.0,
    redis_backend_health_check_interval=25,
    redis_retry_on_timeout=True,
    # --- Queues ---
    task_queues=TASK_QUEUES,
    task_routes=TASK_ROUTES,
    task_default_queue="celery",
)


# ---------------------------------------------------------------------------
# The jobs of a lost connection (2026-12-30)
# ---------------------------------------------------------------------------
# When the connection to Redis is lost, Celery 5.6.2 lets go of the jobs that run: it drops their
# results, and Redis gives them out again. But it keeps them in its list of the jobs at work, for good,
# and does not count their results. At the next deploy the worker waited 30 s for them, and then 30 s
# more for the processes they had run in, which wait at their end until all their results are counted.
# The supervisor gives it 45 s and killed it, so that a job that really was at work then was not put back
# into the queue: it came back only after CELERY_VISIBILITY_TIMEOUT, 12 hours (BUG-1066).
class ForgetLostJobs(bootsteps.StartStopStep):
    """Runs each time the worker has connected to Redis, before it takes a job."""

    def start(self, consumer):
        from celery.worker import state  # not for the API, which only queues jobs: it brings the whole worker

        counters = getattr(getattr(consumer.pool, "_pool", None), "_on_ready_counters", {})
        for request in tuple(state.active_requests):
            state.task_ready(request)
            counter = counters.get(request.worker_pid)  # None: the process is gone
            if counter is not None:
                with counter.get_lock():
                    counter.value += 1


celery_app.steps["consumer"].add(ForgetLostJobs)

# ---------------------------------------------------------------------------
# Beat schedule
# ---------------------------------------------------------------------------
# options.expires, in seconds, is a little less than the time to the entry's next run (2026-12-23).
# Beat goes on sending jobs while no worker takes any: staging's 42 days left 32,195 of them, which
# the next worker would have run one after the other. A worker drops a job it receives after its
# expiry; the next run does the same work, since each of these tasks starts from what is due when it
# runs, not from the time it was sent. tests/test_r3b_worker_a_beat_expiry.py checks every entry.
celery_app.conf.beat_schedule = {
    # === Ingestion (sentiment lane) ===
    "fetch-social-mentions": {
        "task": "ingestion.fetch_all_mentions",
        "schedule": crontab(minute="*/30"),
        "options": {"queue": "sentiment", "expires": 1740},
    },
    "process-mentions": {
        "task": "ingestion.process_pending_mentions",
        "schedule": crontab(minute="*/5"),
        "options": {"queue": "sentiment", "expires": 240},
    },
    # === Pricing ===
    "generate-recommendations": {
        "task": "workers.tasks.pricing_tasks.generate_all_recommendations",
        "schedule": crontab(minute=0),
        "options": {"queue": "celery", "expires": 3300},
    },
    "check-competitor-prices": {
        "task": "workers.tasks.pricing_tasks.check_competitor_prices",
        "schedule": crontab(minute="15,45"),
        "options": {"queue": "celery", "expires": 1740},
    },
    "expire-recommendations": {
        "task": "workers.tasks.pricing_tasks.expire_recommendations",
        "schedule": crontab(minute=0, hour="*/6"),
        "options": {"queue": "celery", "expires": 21000},
    },
    # Gives back the claims of applies that never finished, then applies the AUTO_APPROVED
    # recommendations left behind, with the checks of every automatic apply (2026-12-11).
    "apply-stuck-recommendations": {
        "task": "workers.tasks.pricing_tasks.apply_stuck_recommendations",
        "schedule": crontab(minute="*/15"),
        "options": {"queue": "celery", "expires": 840},
    },
    # === Sync Verification ===
    "verify-price-syncs": {
        "task": "workers.tasks.sync_verification_tasks.verify_price_syncs",
        "schedule": crontab(minute=30, hour="*/6"),
        "options": {"queue": "celery", "expires": 21000},
    },
    "recover-stuck-syncs": {
        "task": "workers.tasks.sync_verification_tasks.recover_stuck_syncs",
        "schedule": crontab(minute="*/5"),
        "options": {"queue": "celery", "expires": 240},
    },
    "check-integration-health": {
        "task": "workers.tasks.sync_verification_tasks.check_all_integration_health",
        "schedule": crontab(minute="*/30"),
        "options": {"queue": "celery", "expires": 1740},
    },
    # Moves stored non-expiring Shopify tokens to expiring ones (required for public apps
    # from 2027-01-01); a no-op once every integration is migrated (2026-12-14).
    "migrate-shopify-tokens-to-expiring": {
        "task": "workers.tasks.sync_verification_tasks.migrate_shopify_tokens_to_expiring",
        "schedule": crontab(minute=20),
        "options": {"queue": "celery", "expires": 3300},
    },
    # Registers every active store's webhooks again: a store gives up those whose deliveries
    # failed for hours, and nothing else brings them back (BUG-645, 2026-12-23).
    "renew-store-webhooks": {
        "task": "webhooks.renew_all",
        "schedule": crontab(hour=5, minute=40),
        "options": {"queue": "celery", "expires": 82800},
    },
    # === Outcome Measurement ===
    "measure-outcomes-7d": {
        "task": "workers.tasks.outcome_measurement_tasks.measure_outcomes_7d",
        "schedule": crontab(hour=2, minute=0),
        "options": {"queue": "celery", "expires": 82800},
    },
    "measure-outcomes-14d": {
        "task": "workers.tasks.outcome_measurement_tasks.measure_outcomes_14d",
        "schedule": crontab(hour=3, minute=0),
        "options": {"queue": "celery", "expires": 82800},
    },
    "measure-outcomes-30d": {
        "task": "workers.tasks.outcome_measurement_tasks.measure_outcomes_30d",
        "schedule": crontab(hour=4, minute=0),
        "options": {"queue": "celery", "expires": 82800},
    },
    # === Benchmark Refresh ===
    "refresh-benchmark-views": {
        "task": "workers.tasks.benchmark_refresh_tasks.refresh_benchmark_views",
        "schedule": crontab(hour=4, minute=30),
        "options": {"queue": "celery", "expires": 82800},
    },
    # === Retrospective Audit ===
    "generate-weekly-audits": {
        "task": "workers.tasks.audit_tasks.generate_weekly_audits",
        "schedule": crontab(hour=5, minute=0, day_of_week="sunday"),
        "options": {"queue": "celery", "expires": 518400},
    },
    # === Alerts ===
    # Turns the merchants' active alert configurations into alerts (BUG-390, 2026-12-16).
    # The task stops itself at 240 s; a run still queued when the next one is due expires.
    "evaluate-alerts": {
        "task": "alerts.evaluate_configurations",
        "schedule": crontab(minute="*/5"),
        "options": {"queue": "celery", "expires": 240},
    },
    # === Payments ===
    # Confirms again the MNEE payments that wait for their transaction (BUG-549, 2026-12-23).
    "confirm-waiting-payments": {
        "task": "payments.confirm_waiting",
        "schedule": crontab(minute="*/10"),
        "options": {"queue": "celery", "expires": 540},
    },
    # === Competitors ===
    # Reads each linked competitor page once a day (BUG-1146, 2026-12-31): every run takes the pages
    # that are due. The task begins no page after 170 s.
    "read-competitor-prices": {
        "task": "competitors.read_prices",
        "schedule": crontab(minute="7-59/10"),
        "options": {"queue": "celery", "expires": 540},
    },
}

# Phase 5 IE schedule — preserved verbatim
from workers.tasks.intelligence_tasks import register_ie_beat_schedule  # noqa: E402

register_ie_beat_schedule(celery_app)
