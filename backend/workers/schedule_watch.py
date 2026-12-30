"""
FILE: backend/workers/schedule_watch.py

Which tasks of the beat schedule no longer succeed (BUG-940, 2026-12-29).

Nobody was told when a scheduled task failed at every run, or no longer ran. Now the worker notes in
Redis when each of them last ended normally, and when and with which type of exception it last failed.
Beat judges each run of the schedule once its time is up, which is when it was due and as long as the
task may run: it was missed if the task has not succeeded since it was due. After two missed runs in a
row the task is overdue: one ERROR line says so, which makes an issue in Sentry, and at most one more a
day while it lasts; one INFO line says that the task works again. GET /health/detailed lists the
overdue tasks.

Beat judges only the runs it was there for. After a start, a deploy, days without a backend or a Redis
that did not answer it goes on with the next run. What it has found stays in Redis: a weekly task is
found, too, although the app is deployed more often than once a week.
"""

import copy
import json
import logging
import time
from datetime import UTC, datetime, timedelta

from celery import Celery
from celery.schedules import BaseSchedule, maybe_schedule

from workers import heartbeat

logger = logging.getLogger(__name__)

SUCCEEDED = "ssp:schedule:succeeded_at"  # a hash: task -> seconds since 1970
FAILED = "ssp:schedule:failed_at"  # a hash: task -> "<seconds since 1970> <type of the exception>"
FOUND = "ssp:schedule:found"  # beat's, JSON: entry of the schedule -> its missed runs, if it has any

# All in seconds
KEEP_FOR = 90 * 24 * 3600
LOOK_EVERY = 30  # the jobs of the schedule are due at full minutes: one look for all those of a minute
# Beat looks when it has sent a job. More than this after its next one was due, Redis was away, or beat
# stood still: the jobs it could not send are no missed runs.
MAY_BE_LATE = 30
TELL_EVERY = 24 * 3600  # that a task is still overdue

_since: dict[str, datetime] = {}  # entry of the schedule -> the time after which its runs are still to be judged
_looks_by: datetime | None = None  # the latest time of beat's next look, unless something went wrong


def note_success(app: Celery, task: str | None) -> None:
    """A task has ended normally, in a process of the worker. Never raises."""
    _note(SUCCEEDED, app, task)


def note_failure(app: Celery, task: str | None, error_type: str) -> None:
    """A task has failed, or was stopped at its hard time limit. Never raises."""
    _note(FAILED, app, task, f" {error_type}")


def _note(key: str, app: Celery, task: str | None, how: str = "") -> None:
    if not heartbeat.is_left_here(heartbeat.WORKER_MARK):
        return
    try:
        if task in {entry["task"] for entry in app.conf.beat_schedule.values()}:
            with heartbeat.connect() as client, client.pipeline(transaction=False) as commands:
                commands.hset(key, task, f"{int(time.time())}{how}")
                commands.expire(key, KEEP_FOR)
                commands.execute()
    except Exception as error:
        _log_failure("The end of a scheduled task could not be noted", error)


def look(app: Celery) -> None:
    """Beat has sent a job: which runs of the schedule were missed, and which tasks are overdue. Never raises."""
    global _since, _looks_by
    if not heartbeat.is_left_here(heartbeat.BEAT_MARK) or not heartbeat.is_due("schedule", LOOK_EVERY):
        return
    try:
        now = _moment(time.time())
        was_here = _looks_by is not None and now <= _looks_by
        since, found, lines, next_jobs = {}, {}, [], []
        with heartbeat.connect() as client:
            succeeded, failed, before = client.hgetall(SUCCEEDED), client.hgetall(FAILED), _read(client.get(FOUND))
            for name, entry in app.conf.beat_schedule.items():
                task, schedule = entry["task"], maybe_schedule(entry["schedule"], app=app)
                time_limit = getattr(app.tasks.get(task), "time_limit", None) or app.conf.task_time_limit or 0
                known = before.get(name)
                if known is None or known["task"] != task:  # the runs an entry's old task missed are not the new one's
                    known = {"missed": [], "told": None}
                record = {**known, "task": task, "succeeded_at": _seconds(succeeded.get(task))}
                since[name] = _judge(record, schedule, time_limit, now, _since.get(name) if was_here else None)
                lines += _tell(record, failed.get(task), now)
                if record["missed"]:
                    found[name] = record
                next_jobs.append(next_run(schedule, now + timedelta(seconds=LOOK_EVERY)))
            client.set(FOUND, json.dumps(found), ex=KEEP_FOR)
    except Exception as error:
        _log_failure("The runs of the schedule could not be judged", error)
        return
    _since, _looks_by = since, min(next_jobs) + timedelta(seconds=MAY_BE_LATE)
    for level, message, *arguments in lines:  # only now: what could not be kept would be told again
        logger.log(level, message, *arguments)


def _judge(record: dict, schedule: BaseSchedule, time_limit: float, now: datetime, since: datetime | None) -> datetime:
    """
    Adds the runs after `since` that were missed to an entry's record; None: beat was not there until now.
    Returns the time after which its runs are still to be judged at the next look.
    """
    missed, success = record["missed"], record["succeeded_at"] or 0
    if since is None:
        since = now
        if len(missed) == 1 and next_run(schedule, _moment(missed[0])) <= now:
            missed = []  # nobody knows what became of the run after it
    since = max(since, _moment(success))  # an interval begins anew with each run
    while (run := next_run(schedule, since)) + timedelta(seconds=time_limit) <= now:
        since, missed = run, [*missed, int(run.timestamp())]
    record["missed"] = [at for at in missed if at > success][-2:]
    return since


def _tell(record: dict, failure: str | None, now: datetime) -> list[tuple]:
    """The line to log about an entry, if any. `told` is the missed run that the last ERROR line was about."""
    task, missed, told, success = (record[key] for key in ("task", "missed", "told", "succeeded_at"))
    if len(missed) < 2:
        record["told"] = None
        return [(logging.INFO, "Scheduled task %s works again", task)] if told else []
    if told and missed[-1] - told < TELL_EVERY:
        return []
    record["told"] = missed[-1]
    failed_at = _seconds(failure)
    failed = failed_at is not None and failed_at >= (success or 0)
    # The task's name is part of the template: Sentry makes one issue of the lines about one task
    template = (
        f"Scheduled task {task.replace('%', '%%')} is overdue: two of its runs in a row passed without a success."
        " Last success: %s. Last failure since then: %s"
    )
    how = f"{failure.partition(' ')[2]}, {_ago(failed_at, now)}" if failed else "none known"
    return [(logging.ERROR, template, "none known" if success is None else _ago(success, now), how)]


def next_run(schedule: BaseSchedule, after: datetime) -> datetime:
    """The first time after `after` that a schedule is due, by its own rule."""
    own = copy.copy(schedule)  # the scheduler uses the other one
    own.app, own.nowfun = schedule.app, lambda: after
    return after + own.remaining_estimate(after)


def overdue_tasks(found: str | None) -> list[dict] | None:
    """The overdue tasks, from what beat has left under FOUND; None when it has not looked at the schedule yet."""
    if found is None:
        return None
    return [
        {"task": record["task"], "last_success_seconds_ago": heartbeat.seconds_since(record["succeeded_at"])}
        for record in _read(found).values()
        if len(record["missed"]) == 2
    ]


def _read(found: str | None) -> dict[str, dict]:
    """All of it, or nothing if it is not what this version of the app writes."""
    try:
        records = json.loads(found or "{}")
        if all({"task", "missed", "told", "succeeded_at"} <= set(record) for record in records.values()):
            return records
    except (ValueError, TypeError, AttributeError):
        pass
    return {}


def _moment(seconds: float) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


def _seconds(text: str | None) -> int | None:
    try:
        return int((text or "").split()[0])
    except (IndexError, ValueError):
        return None


def _ago(at: int, now: datetime) -> str:
    minutes = max(0, int(now.timestamp()) - at) // 60
    return f"{minutes} min ago" if minutes < 120 else f"{minutes // 60} h ago"


def _log_failure(what: str, error: Exception) -> None:
    """The type only: the text of a connection error can name the host."""
    if heartbeat.is_due(what, heartbeat.LOG_EVERY):
        logger.warning("%s (%s)", what, type(error).__name__)
