"""
A scheduled job that waited until its next run is due is dropped, not run (2026-12-23).

Beat goes on sending jobs while no worker takes any. On staging the worker stopped taking jobs
when Redis restarted on 2026-09-05; 42 days later the broker's lists held 32,195 jobs of the
schedule, none with an expiry: a worker that came back would have run them all, one after the
other (thousands of runs of tasks that call a model or a store), each doing what the newest one
does anyway. Now every entry of the schedule has options.expires, a little less than the time to
its next run: a worker that receives the job after that acknowledges it without running it.

The whole schedule is checked as it is after import, the Intelligence Environment's entries
(IE_BEAT_SCHEDULE, merged by register_ie_beat_schedule) included. For each entry:

  * expires is below the shortest time between two of its runs, so that jobs of one entry never
    pile up: at most one waits;
  * expires is at least half of that time, so that a worker that is busy, or away for a moment
    (a deploy), still runs the job.

A new entry without options.expires fails here.
"""

import importlib
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from unittest.mock import MagicMock

import pytest
from celery.beat import Scheduler
from celery.schedules import crontab, maybe_schedule

# Ten days from a Saturday: a weekly entry of any day but Tuesday to Friday runs twice in them.
FIRST_DAY = datetime(2026, 12, 26, tzinfo=UTC)
DAYS = 10


@pytest.fixture
def celery_app(mock_core_config):
    # When this is the first import of workers.celery_app in the run, conftest's stand-in
    # settings are the ones it reads: give them a URL Celery can parse. Nothing connects to it.
    mock_core_config.settings.REDIS_URL = "redis://localhost:6379/15"
    return importlib.import_module("workers.celery_app").celery_app


def runs(schedule: crontab) -> list[datetime]:
    """The times `schedule` is due in the DAYS days from FIRST_DAY."""
    minutes = (FIRST_DAY + timedelta(minutes=number) for number in range(DAYS * 24 * 60))
    return [
        moment
        for moment in minutes
        if moment.minute in schedule.minute
        and moment.hour in schedule.hour
        and moment.isoweekday() % 7 in schedule.day_of_week  # crontab's days: Sunday is 0
        and moment.day in schedule.day_of_month
        and moment.month in schedule.month_of_year
    ]


def shortest_gap(schedule) -> float:
    """The shortest time between two runs of an entry's schedule in those days, in seconds."""
    schedule = maybe_schedule(schedule)
    if not isinstance(schedule, crontab):  # an interval: seconds, a timedelta, schedule(run_every=...)
        return schedule.run_every.total_seconds()
    due = runs(schedule)
    assert len(due) >= 2, f"{schedule} runs less than twice in {DAYS} days: look at more days"
    return min((later - earlier).total_seconds() for earlier, later in pairwise(due))


@pytest.mark.parametrize(
    ("schedule", "seconds"),
    [
        (crontab(minute="*/5"), 300),
        (crontab(minute="15,45"), 1800),
        (crontab(minute="0,10"), 600),  # the shortest: the next is 50 minutes later
        (crontab(minute=20), 3600),
        (crontab(minute=30, hour="*/6"), 6 * 3600),
        (crontab(minute=0, hour=2), 24 * 3600),
        (crontab(minute=0, hour=5, day_of_week="sunday"), 7 * 24 * 3600),
        (timedelta(minutes=10), 600),
        (30.0, 30),
    ],
)
def test_the_shortest_gap_of_known_schedules(schedule, seconds):
    assert shortest_gap(schedule) == seconds


def test_the_schedule_is_the_whole_one(celery_app):
    ie_schedule = importlib.import_module("workers.tasks.intelligence_tasks").IE_BEAT_SCHEDULE
    schedule = celery_app.conf.beat_schedule

    assert {"process-mentions", "generate-recommendations", "evaluate-alerts"} <= set(schedule)
    assert len(ie_schedule) >= 10
    assert set(ie_schedule) <= set(schedule)


def test_every_scheduled_job_expires_before_its_next_run(celery_app):
    wrong = {}
    for name, entry in celery_app.conf.beat_schedule.items():
        expires = (entry.get("options") or {}).get("expires")
        gap = shortest_gap(entry["schedule"])
        if isinstance(expires, bool) or not isinstance(expires, (int, float)) or not gap / 2 <= expires < gap:
            wrong[name] = f"expires {expires}, runs every {gap:.0f} s"

    assert wrong == {}


def test_the_ie_entries_keep_their_task_and_their_time(celery_app):
    ie_schedule = importlib.import_module("workers.tasks.intelligence_tasks").IE_BEAT_SCHEDULE

    for name, given in ie_schedule.items():
        entry = celery_app.conf.beat_schedule[name]
        assert entry["task"] == given["task"]
        assert entry["schedule"] == crontab(
            minute=given["schedule"]["minute"],
            hour=given["schedule"]["hour"],
            day_of_week=given["schedule"].get("day_of_week", "*"),
        )


def test_beat_sends_each_job_with_its_expiry(celery_app, monkeypatch):
    sent = []
    monkeypatch.setattr(celery_app, "send_task", lambda *args, **options: sent.append(options.get("expires")))
    scheduler = Scheduler(app=celery_app, lazy=True)
    scheduler.merge_inplace(celery_app.conf.beat_schedule)

    for name, entry in scheduler.schedule.items():
        scheduler.apply_async(entry, producer=MagicMock(), advance=False)
        assert sent.pop() == celery_app.conf.beat_schedule[name]["options"]["expires"], name
        assert sent == [], name
