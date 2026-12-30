"""
What a Celery worker and beat have once they are up (step cross, 2026-12-23).

Two steps of the round edited workers/celery_app.py at the same time: alerts added a task module
and a beat entry, workerobs the receivers of Celery's signals. Here the entry point and every
module of its include list are imported in an interpreter of their own, as a worker does when it
starts, and the result is read from Celery itself. (tests/test_celery_task_names.py compares the
names in the source.)
"""

import json

import pytest

from tests.test_all_modules_import import _run

# One interpreter that imports the whole worker.
pytestmark = [pytest.mark.slow, pytest.mark.timeout(300)]

WHAT_A_WORKER_LOADS = """
import importlib, json, logging, weakref

logging.disable(logging.CRITICAL)
from celery import signals
from celery.utils.dispatch import Signal
from workers.celery_app import celery_app
from workers.supervisor import COMMANDS

for module in celery_app.conf.include:
    importlib.import_module(module)

conf = celery_app.conf
schedule = {}
for entry, spec in conf.beat_schedule.items():
    task = celery_app.tasks.get(spec["task"])
    schedule[entry] = task and {
        "soft limit": task.soft_time_limit or conf.task_soft_time_limit,
        "hard limit": task.time_limit or conf.task_time_limit,
        "queue": celery_app.amqp.router.route(dict(spec["options"]), spec["task"])["queue"].name,
    }

receivers = {}
for name, signal in vars(signals).items():
    if isinstance(signal, Signal):
        functions = [entry() if isinstance(entry, weakref.ref) else entry for _, entry in signal.receivers]
        ours = sorted(f.__name__ for f in functions if f is not None and f.__module__.startswith("workers."))
        if ours:
            receivers[name] = ours

worker = COMMANDS["worker"]
print("LOADED " + json.dumps({
    "schedule": schedule,
    "receivers": receivers,
    "queues read": worker[worker.index("-Q") + 1].split(","),
    "visibility timeout": conf.broker_transport_options["visibility_timeout"],
}))
"""


@pytest.fixture(scope="module")
def worker() -> dict:
    result = _run(WHAT_A_WORKER_LOADS)
    assert result.returncode == 0, f"the worker cannot be loaded:\n{result.stderr[-2000:]}"
    [loaded] = [line.removeprefix("LOADED ") for line in result.stdout.splitlines() if line.startswith("LOADED ")]
    return json.loads(loaded)


def test_the_worker_knows_every_scheduled_task(worker):
    """A worker rejects a job whose task none of its modules defines."""
    unknown = [entry for entry, task in worker["schedule"].items() if task is None]

    assert unknown == []
    assert "evaluate-alerts" in worker["schedule"]


def test_every_scheduled_task_has_its_time_limits(worker):
    """Of its own, or the app's. A job that ran past the broker's visibility timeout would be sent
    to a second worker while the first one still runs it."""
    for entry, task in worker["schedule"].items():
        soft, hard = task["soft limit"], task["hard limit"]
        assert 0 < soft < hard < worker["visibility timeout"], f"{entry}: {soft} s, {hard} s"

    alerts = worker["schedule"]["evaluate-alerts"]  # stops before the next run, 5 minutes later
    assert (alerts["soft limit"], alerts["hard limit"]) == (240, 300)


def test_the_worker_reads_the_queue_of_every_scheduled_task(worker):
    unread = {
        entry: task["queue"] for entry, task in worker["schedule"].items() if task["queue"] not in worker["queues read"]
    }

    assert unread == {}


def test_each_receiver_is_connected_once_and_where_it_belongs(worker):
    """The signal decides the process a receiver runs in. When this list changes, check the process."""
    assert worker["receivers"] == {
        # the worker's main process and beat, instead of Celery's own logging
        "setup_logging": ["use_the_apps_logging"],
        # the worker's main process
        "celeryd_after_setup": ["leave_marks_in_a_worker_process", "log_worker_broker", "start_sentry_before_the_pool"],
        "worker_before_create_process": ["send_the_waiting_events"],
        # each pool child, where the tasks run
        "worker_process_init": ["configure_worker_process", "leave_marks_in_a_worker_process", "setup_event_loop"],
        "worker_process_shutdown": ["send_the_waiting_events"],
        "task_prerun": ["begin_a_new_sentry_scope", "correlate_lines_with_the_task", "mark_a_job"],
        "task_postrun": ["end_the_tasks_correlation", "mark_a_job"],
        "task_success": ["note_a_success"],
        # the pool child, or the main process for a task stopped at its hard limit
        "task_failure": ["log_task_failure", "note_a_failure"],
        # beat
        "beat_init": ["configure_beat", "leave_marks_in_beat", "log_beat_broker"],
        # whoever sends a job; only beat leaves a mark and looks
        "after_task_publish": ["look_at_the_schedule", "mark_a_sent_job"],
    }
