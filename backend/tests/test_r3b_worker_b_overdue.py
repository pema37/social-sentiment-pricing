"""
Somebody is told when a task of the beat schedule no longer succeeds (BUG-940, 2026-12-29).

A scheduled task that failed at every run, or that no longer ran, left at most lines in the log. The
worker now notes when each of them last succeeded and how it last failed, and beat judges every run of
the schedule (workers/schedule_watch.py). What must hold:

  * every entry of the schedule is watched, by its own times, without a second list;
  * two missed runs in a row, each with the time its task may take, make one ERROR line, at most one a
    day while it lasts, and one INFO line when the task works again;
  * a start, a deploy, days without a backend and a Redis that is away are no missed runs;
  * nothing of it raises into a job or into beat.

Beat is played on the test's clock, which jumps from one job it sends to the next. Redis is a
dictionary here; one test uses the real client and a socket.
"""

import copy
import importlib
import json
import logging
import math
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import redis
import structlog
from celery import Celery
from celery.app.trace import build_tracer
from celery.exceptions import Ignore, Reject, TimeLimitExceeded
from celery.schedules import crontab, maybe_schedule
from celery.signals import after_task_publish, beat_init, celeryd_after_setup, task_failure

from tests.test_r3b_worker_b_heartbeat import RedisServer
from tests.test_r3b_workerobs_celery_signals import hide_the_receivers_of_other_copies

WORKER_MARK, BEAT_MARK = "ssp:worker:last_job_at", "ssp:beat:last_sent_at"
SUCCEEDED, FAILED, FOUND = "ssp:schedule:succeeded_at", "ssp:schedule:failed_at", "ssp:schedule:found"

SECOND, MINUTE = timedelta(seconds=1), timedelta(minutes=1)
HOUR, DAY = timedelta(hours=1), timedelta(days=1)
SATURDAY = datetime(2026, 12, 26, 0, 2, tzinfo=UTC)
TIME_LIMIT = 5 * MINUTE  # of the tasks here, as the app's own
SECRET = "merchant-secret-7c1"
AWAY = redis.exceptions.ConnectionError("Error 61 connecting to cache-9c1e.prod.internal.example:6380")


class FakeRedis(dict):
    """The keys, as redis-py hands them out with decode_responses. `error`: what a connection raises instead."""

    error = None

    def connect(self):
        if self.error:
            raise self.error
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def pipeline(self, transaction):
        return self

    def execute(self):
        pass

    def hset(self, key, field, value):
        self.setdefault(key, {})[field] = value

    def hgetall(self, key):
        return dict(self.get(key, {}))

    def expire(self, key, seconds):
        pass

    def set(self, key, value, ex):
        self[key] = value


@pytest.fixture
def clock():
    clock = SimpleNamespace(now=SATURDAY)
    clock.time = lambda: clock.now.timestamp() + 0.2  # beat is a moment late
    clock.monotonic = clock.time
    return clock


@pytest.fixture
def heartbeat(mock_core_config, monkeypatch, clock):
    module = importlib.import_module("workers.heartbeat")
    monkeypatch.setattr(module, "settings", SimpleNamespace(REDIS_URL="redis://127.0.0.1:1/0"))  # nobody is there
    monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(module, "_leaves", {})
    monkeypatch.setattr(module, "_last", {})
    return module


@pytest.fixture
def redis_(heartbeat, monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(heartbeat, "connect", fake.connect)
    return fake


@pytest.fixture
def watch(heartbeat, monkeypatch, clock):
    module = importlib.import_module("workers.schedule_watch")
    monkeypatch.setattr(module, "heartbeat", heartbeat)
    monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(module, "_since", {})
    monkeypatch.setattr(module, "_looks_by", None)
    return module


@pytest.fixture
def the_schedule(mock_core_config):
    """The whole schedule, as beat has it after import."""
    # When this is the first import of workers.celery_app in the run, conftest's stand-in
    # settings are the ones it reads: give them a URL Celery can parse. Nothing connects to it.
    mock_core_config.settings.REDIS_URL = "redis://localhost:6379/15"
    entries = importlib.import_module("workers.celery_app").celery_app.conf.beat_schedule
    return {name: {**entry, "schedule": copy.copy(entry["schedule"])} for name, entry in entries.items()}


def only(schedule=None, task="t.five"):
    return {"the-entry": {"task": task, "schedule": schedule or crontab(minute="*/5"), "options": {}}}


def runs(schedule, start, end) -> list[datetime]:
    """When a crontab is due, from `start` to just before `end`, by its own fields."""
    first, last = (math.ceil(moment.timestamp() / 60) for moment in (start, end))
    minutes = (datetime.fromtimestamp(number * 60, UTC) for number in range(first, last))
    return [
        moment
        for moment in minutes
        if moment.minute in schedule.minute
        and moment.hour in schedule.hour
        and moment.isoweekday() % 7 in schedule.day_of_week  # crontab's days: Sunday is 0
        and moment.day in schedule.day_of_month
        and moment.month in schedule.month_of_year
    ]


def first_look_from(moment, every=5 * MINUTE) -> datetime:
    """Beat's first look at or after a moment, when it sends a job at every full `every`."""
    step = every.total_seconds()
    return datetime.fromtimestamp(math.ceil(moment.timestamp() / step) * step, UTC)


class Beat:
    """
    Beat with a schedule, on the test's clock. The tasks named in `works` succeed 10 s after each of their
    runs, those in `fails` fail. restart() is a deploy: a new process, the same Redis.
    """

    def __init__(self, schedule, watch, redis_, clock, caplog):
        self.app = Celery("t", broker="memory://", set_as_current=False)
        self.app.conf.update(beat_schedule=schedule, timezone="UTC", enable_utc=True)
        self.app.conf.task_time_limit = TIME_LIMIT.seconds
        self.watch, self.redis, self.clock, self.caplog = watch, redis_, clock, caplog
        self.works, self.fails = set(), set()
        self.log = []  # (when, the record)
        caplog.set_level(logging.INFO, logger="workers.schedule_watch")
        self.restart()

    def restart(self):
        self.watch._since, self.watch._looks_by = {}, None
        self.watch.heartbeat._leaves.clear()
        self.watch.heartbeat.this_process_leaves(BEAT_MARK)

    def go_on(self, time, every=5 * MINUTE):
        """Sends a job at every full 5 minutes. The jobs that are due then run after beat has looked."""
        until = self.clock.now + time
        while (at := first_look_from(self.clock.now + SECOND, every)) <= until:
            self._run_tasks(at)
            self.watch.look(self.app)
            self.log += [(at, record) for record in self.caplog.records]
            self.caplog.clear()
        self._run_tasks(until)

    def _run_tasks(self, until):
        for entry in self.app.conf.beat_schedule.values():
            task = entry["task"]
            for run in runs(entry["schedule"], self.clock.now, until) if task in self.works | self.fails else ():
                ends = int(run.timestamp()) + 10
                if task in self.works:
                    self.redis.hset(SUCCEEDED, task, str(ends))
                else:
                    self.redis.hset(FAILED, task, f"{ends} sqlalchemy.exc.OperationalError")
        self.clock.now = until

    def said(self):
        return [(record.levelname, record.getMessage()) for _, record in self.log]

    def errors(self):
        return [(at, record) for at, record in self.log if record.levelno == logging.ERROR]


@pytest.fixture
def beat(watch, redis_, clock, caplog):
    return lambda schedule: Beat(schedule, watch, redis_, clock, caplog)


# =====================================================================
# The whole schedule
# =====================================================================


def test_the_next_run_of_every_entry_is_the_one_its_crontab_names(watch, the_schedule):
    app = Celery("t", set_as_current=False)
    app.conf.update(timezone="UTC", enable_utc=True)
    starts = [SATURDAY, datetime(2026, 12, 27, 5, 0, tzinfo=UTC), datetime(2027, 2, 28, 23, 59, 59, tzinfo=UTC)]

    for name, entry in the_schedule.items():
        for start in starts:
            schedule = maybe_schedule(entry["schedule"], app=app)
            due = watch.next_run(schedule, start)
            expected = runs(schedule, start + SECOND, start + 15 * DAY)[:2]
            assert [due, watch.next_run(schedule, due)] == expected, f"{name} after {start}"


def test_beat_s_own_schedule_is_left_alone(beat):
    """The scheduler asks the same object, with a clock of its own, what is due now."""
    beat = beat(only())

    beat.go_on(HOUR)

    assert beat.app.conf.beat_schedule["the-entry"]["schedule"].nowfun is None


def test_every_entry_has_a_task_of_its_own(the_schedule):
    """A success is noted by the task's name: it would hide a second entry of the task that no longer runs."""
    tasks = [entry["task"] for entry in the_schedule.values()]

    assert sorted(set(tasks)) == sorted(tasks)


def test_what_is_noted_is_kept_for_longer_than_two_runs_of_every_entry(watch, the_schedule):
    for name, entry in the_schedule.items():
        _, _, third, *_ = runs(entry["schedule"], SATURDAY, SATURDAY + 22 * DAY)
        assert third - SATURDAY < timedelta(seconds=watch.KEEP_FOR), name


def test_every_task_of_the_schedule_is_told_after_two_missed_runs_and_not_before(beat, the_schedule, monkeypatch):
    beat, half_an_hour = beat(the_schedule), 30 * MINUTE  # fewer looks than in life: this takes long enough
    monkeypatch.setattr(beat.watch, "MAY_BE_LATE", 3600)

    beat.go_on(9 * DAY, every=half_an_hour)

    told = {}
    for at, record in beat.errors():
        told.setdefault(record.getMessage().split()[2], at)
    start = first_look_from(SATURDAY, half_an_hour)  # what was before beat's first look is not known
    for entry in the_schedule.values():
        _, second, *_ = runs(entry["schedule"], start + SECOND, start + 9 * DAY)
        assert told[entry["task"]] == first_look_from(second + TIME_LIMIT, half_an_hour), entry["task"]


def test_a_schedule_whose_tasks_all_work_is_silent_whatever_becomes_of_redis_and_the_app(
    beat, the_schedule, redis_, monkeypatch
):
    beat, half_an_hour = beat(the_schedule), 30 * MINUTE
    monkeypatch.setattr(beat.watch, "MAY_BE_LATE", 3600)
    tasks = beat.works = {entry["task"] for entry in the_schedule.values()}
    # The app was off for 40 days
    redis_[SUCCEEDED] = dict.fromkeys(tasks, str(int((SATURDAY - 40 * DAY).timestamp())))
    beat.go_on(2 * DAY, every=half_an_hour)

    beat.works = set()  # and is off again
    beat.clock.now += 6 * DAY
    beat.works = tasks
    beat.restart()
    beat.go_on(DAY, every=half_an_hour)

    redis_.clear()  # it was started again, without its data
    beat.go_on(DAY, every=half_an_hour)

    assert beat.log == []
    assert json.loads(redis_[FOUND]) == {}


# =====================================================================
# When a run is missed
# =====================================================================


@pytest.mark.parametrize("interval", [1800.0, timedelta(minutes=30)])
def test_an_interval_counts_from_the_last_success(beat, redis_, clock, interval):
    """Nobody but beat's scheduler knows when it began: here the task runs 17 and 47 minutes past the hour."""
    beat = beat(only(interval))
    beat.go_on(15 * MINUTE)

    for _ in range(5):
        redis_.hset(SUCCEEDED, "t.five", str(int(clock.now.timestamp())))
        last = clock.now
        beat.go_on(30 * MINUTE)
    assert beat.log == []

    beat.go_on(3 * HOUR)
    [(at, _)] = beat.errors()
    assert at == first_look_from(last + 2 * 30 * MINUTE + TIME_LIMIT)


def test_an_interval_that_never_succeeded_counts_from_beat_s_start(beat):
    beat = beat(only(1700.0))

    beat.go_on(3 * HOUR)

    [(at, _)] = beat.errors()
    assert at == first_look_from(first_look_from(SATURDAY) + 2 * 1700 * SECOND + TIME_LIMIT)


def test_a_task_that_may_take_longer_has_longer(beat):
    beat = beat(only(crontab(minute=0)))

    @beat.app.task(name="t.five", time_limit=1500, shared=False)
    def slow():
        pass

    beat.go_on(4 * HOUR)

    [(at, _)] = beat.errors()
    assert at == datetime(2026, 12, 26, 2, 25, tzinfo=UTC)


def test_a_late_success_makes_a_missed_run_good(beat, redis_, clock):
    """The job waited behind others, or a worker process died and the job ran again."""
    beat = beat(only(crontab(minute=0)))

    for _ in range(12):
        beat.go_on(30 * MINUTE)  # to the half hour: this hour's run counts as missed by now
        redis_.hset(SUCCEEDED, "t.five", str(int(clock.now.timestamp())))
        beat.go_on(30 * MINUTE)

    assert beat.log == []


def test_a_weekly_task_is_found_although_the_app_is_deployed_every_day(beat):
    beat = beat(only(crontab(minute=0, hour=5, day_of_week="sunday")))

    for _ in range(12):
        beat.go_on(DAY)
        beat.restart()

    [(at, _)] = beat.errors()
    assert at == datetime(2027, 1, 3, 5, 5, tzinfo=UTC)  # the second Sunday


def test_a_missed_run_before_a_stop_and_one_after_it_are_not_two_in_a_row(beat, redis_):
    beat = beat(only())
    beat.works = {"t.five"}
    beat.go_on(HOUR)
    beat.works = set()
    beat.go_on(10 * MINUTE)  # one missed run, and the backend stops
    assert len(json.loads(redis_[FOUND])["the-entry"]["missed"]) == 1

    beat.clock.now += 3 * DAY
    beat.restart()
    beat.go_on(13 * MINUTE)  # the first run after it is missed too: the worker is still starting
    assert len(json.loads(redis_[FOUND])["the-entry"]["missed"]) == 1
    beat.works = {"t.five"}
    beat.go_on(HOUR)

    assert beat.log == []


@pytest.mark.parametrize("minutes", [1, 2, 4, 5, 6, 9, 11, 40])
@pytest.mark.parametrize(("schedule", "time_limit"), [("*/5", 300), ("*/5", 20), ("*", 20)])
def test_while_redis_is_away_no_run_counts_as_missed(beat, redis_, schedule, time_limit, minutes):
    """No job can be sent then, and no success be noted. Beat sends one every minute else."""
    beat = beat(only(crontab(minute=schedule)))
    beat.app.conf.task_time_limit = time_limit

    for begins in range(5):  # so many minutes after a run
        beat.works = {"t.five"}
        beat.go_on(first_look_from(beat.clock.now + 30 * MINUTE) + begins * MINUTE - beat.clock.now, every=MINUTE)
        redis_.error, beat.works = AWAY, set()
        beat.go_on(minutes * MINUTE, every=MINUTE)
        redis_.error = None
    beat.works = {"t.five"}
    beat.go_on(HOUR, every=MINUTE)

    assert set(beat.said()) == {("WARNING", "The runs of the schedule could not be judged (ConnectionError)")}


# =====================================================================
# What is said, and how often
# =====================================================================


def test_the_line_names_the_task_its_last_success_and_its_last_failure(beat):
    beat = beat(only(crontab(minute=0)))
    beat.works = {"t.five"}
    beat.go_on(2 * HOUR)  # succeeds at 01:00 and 02:00
    beat.works, beat.fails = set(), {"t.five"}

    beat.go_on(3 * HOUR)

    [(at, record)] = beat.errors()
    assert at == datetime(2026, 12, 26, 4, 5, tzinfo=UTC)
    assert record.getMessage() == (
        "Scheduled task t.five is overdue: two of its runs in a row passed without a success. "
        "Last success: 2 h ago. Last failure since then: sqlalchemy.exc.OperationalError, 4 min ago"
    )


def test_what_is_not_known_is_said_so(beat, redis_, clock):
    beat = beat(only())
    beat.go_on(HOUR)
    [(_, line)] = beat.said()
    assert line.endswith("Last success: none known. Last failure since then: none known")

    # A failure from before the last success says nothing about now: the task no longer runs
    redis_.clear()
    now = int(clock.now.timestamp())
    redis_[SUCCEEDED], redis_[FAILED] = {"t.five": str(now - 60)}, {"t.five": f"{now - 600} ValueError"}
    beat.restart()
    beat.go_on(HOUR)
    [_, (_, line)] = beat.said()
    assert line.endswith("Last success: 19 min ago. Last failure since then: none known")


def test_one_task_makes_one_template(beat):
    """Sentry groups lines by their template: one issue for each task."""
    beat = beat(only(task="odd%sname"))
    beat.works = {"odd%sname"}
    beat.go_on(HOUR)
    beat.works = set()

    beat.go_on(2 * DAY)

    [(_, first), (_, second)] = beat.errors()
    assert first.msg == second.msg and first.args != second.args
    assert first.getMessage().startswith("Scheduled task odd%sname is overdue: ")


@pytest.mark.parametrize("schedule", [crontab(minute="*/5"), crontab(minute=0, hour=5)])
def test_it_is_said_once_a_day_and_once_when_the_task_works_again(beat, schedule):
    beat = beat(only(schedule))

    beat.go_on(5 * DAY)
    first, *others = [at for at, _ in beat.errors()]
    assert len(others) >= 3
    assert [at - first for at in others] == [number * DAY for number in range(1, len(others) + 1)]
    assert len(beat.log) == 1 + len(others)

    beat.log, beat.works = [], {"t.five"}
    beat.go_on(2 * DAY)
    assert beat.said() == [("INFO", "Scheduled task t.five works again")]

    # What goes wrong then is said at once, however short ago the last line was
    beat.log, beat.works = [], set()
    beat.go_on(2 * DAY)
    assert beat.errors()


def test_a_deploy_says_nothing_again_before_the_task_has_had_a_chance(beat):
    beat = beat(only())
    beat.go_on(HOUR)
    assert len(beat.errors()) == 1

    beat.restart()
    beat.go_on(HOUR)
    assert len(beat.errors()) == 1

    # Two days later: this deploy has mended the task
    beat.clock.now += 2 * DAY
    beat.restart()
    beat.works = {"t.five"}
    beat.go_on(HOUR)
    assert [level for level, _ in beat.said()] == ["ERROR", "INFO"]


def test_another_task_under_an_entrys_name_has_missed_nothing_yet(beat, redis_, watch):
    """A deploy that moves a task to another module gives the entry another task: its first run is still to come."""
    beat = beat(only(crontab(minute=0, hour=3)))
    beat.go_on(2 * DAY)
    assert [record["task"] for record in watch.overdue_tasks(redis_[FOUND])] == ["t.five"]

    beat.app.conf.beat_schedule = only(crontab(minute=0, hour=3), task="t.moved")
    beat.restart()
    beat.go_on(HOUR)
    assert watch.overdue_tasks(redis_[FOUND]) == []

    beat.go_on(2 * DAY)  # it fails as the old one did, and is told by its own name
    assert [record["task"] for record in watch.overdue_tasks(redis_[FOUND])] == ["t.moved"]
    assert [message.split()[2] for _, message in beat.said()] == ["t.five", "t.moved"]


def test_what_could_not_be_kept_is_not_said(beat, redis_, monkeypatch):
    """Else the next look would say it again, and each one after it."""
    beat = beat(only())
    beat.go_on(17 * MINUTE)  # to 00:19; the look at 00:20 finds the second missed run

    def refuse(*_, **__):
        raise redis.exceptions.ReadOnlyError("You can't write against a read only replica.")

    with monkeypatch.context() as patch:
        patch.setattr(redis_, "set", refuse)
        beat.go_on(3 * MINUTE)
    assert beat.said() == [("WARNING", "The runs of the schedule could not be judged (ReadOnlyError)")]

    beat.go_on(HOUR)  # begins anew at 00:25
    [(at, _)] = beat.errors()
    assert at == datetime(2026, 12, 26, 0, 40, tzinfo=UTC)


@pytest.mark.parametrize("found", ["no JSON", "[1]", "null", '{"the-entry": 5}', '{"the-entry": {"task": "t.five"}}'])
def test_what_redis_holds_can_be_anything(beat, redis_, watch, found):
    beat = beat(only())
    redis_[FOUND] = found
    redis_[SUCCEEDED], redis_[FAILED] = {"t.five": "no time"}, {"t.five": ""}
    assert watch.overdue_tasks(found) == []

    beat.go_on(HOUR)

    assert len(beat.errors()) == 1


def test_the_health_route_gets_the_overdue_tasks(beat, redis_, watch):
    beat = beat({**only(), "another": {"task": "t.hourly", "schedule": crontab(minute=0), "options": {}}})
    assert watch.overdue_tasks(redis_.get(FOUND)) is None  # beat has not looked yet
    beat.works = {"t.five", "t.hourly"}
    beat.go_on(HOUR)
    assert watch.overdue_tasks(redis_[FOUND]) == []

    beat.works = {"t.hourly"}
    beat.go_on(HOUR)  # t.five succeeded last at 01:00:10
    assert watch.overdue_tasks(redis_[FOUND]) == [{"task": "t.five", "last_success_seconds_ago": 62 * 60 - 10}]


def test_only_beat_looks(watch, redis_):
    app = Celery("t", set_as_current=False)
    app.conf.beat_schedule = only()

    watch.look(app)  # the API has sent a job
    watch.heartbeat.this_process_leaves(WORKER_MARK)
    watch.look(app)  # a task has

    assert redis_ == {}


# =====================================================================
# What the worker notes
# =====================================================================

A_SCHEDULED_TASK = "alerts.evaluate_configurations"


@pytest.fixture
def worker(watch, heartbeat, the_schedule, monkeypatch):
    """The receivers of workers/celery_app.py in a process of the worker. run(): a task, by Celery's own tracer."""
    module = importlib.import_module("workers.celery_app")
    monkeypatch.setattr(module, "schedule_watch", watch)
    monkeypatch.setattr(module, "heartbeat", heartbeat)
    monkeypatch.setattr(module, "configure_app_logging", lambda *_, **__: None)
    monkeypatch.setattr(module, "configure_app_sentry", lambda: None)
    hide_the_receivers_of_other_copies(module, monkeypatch)
    heartbeat.this_process_leaves(WORKER_MARK)

    def run(body, name=A_SCHEDULED_TASK):
        app = Celery("t", broker="memory://", backend="cache+memory://", set_as_current=False)
        task = app.task(name=name, bind=True, shared=False)(body)  # shared, every other app would get it
        request = {"id": "6d89e3c5", "delivery_info": {"exchange": "", "routing_key": "celery"}}
        build_tracer(name, task, app=app)("6d89e3c5", (), {}, request)

    yield SimpleNamespace(run=run, app=module.celery_app)
    structlog.contextvars.unbind_contextvars("component")  # this process is no worker and no beat


def leave_the_work_to_the_run_that_holds_the_lock(self):
    return {"skipped": "locked"}


def fail_with(error):
    def body(self):
        raise error

    return body


def noted(redis_):
    return {key: value for key, value in redis_.items() if key != WORKER_MARK}


def test_a_task_that_ends_normally_has_succeeded_and_one_that_raises_has_failed(worker, redis_, clock):
    worker.run(leave_the_work_to_the_run_that_holds_the_lock)
    at = int(clock.time())
    assert noted(redis_) == {SUCCEEDED: {A_SCHEDULED_TASK: str(at)}}

    clock.now += HOUR
    worker.run(fail_with(ConnectionError(SECRET)))
    assert noted(redis_) == {
        SUCCEEDED: {A_SCHEDULED_TASK: str(at)},
        FAILED: {A_SCHEDULED_TASK: f"{at + 3600} ConnectionError"},
    }


@pytest.mark.parametrize("error", [Ignore(), Reject("later", requeue=False)])
def test_what_is_neither_is_not_noted(worker, redis_, error):
    worker.run(fail_with(error))

    assert noted(redis_) == {}


def test_a_retry_is_neither(worker, redis_):
    def body(self):
        raise self.retry(exc=ValueError(SECRET), countdown=60)

    worker.run(body)

    assert noted(redis_) == {}


def test_only_the_tasks_of_the_schedule_are_noted(worker, redis_):
    worker.run(leave_the_work_to_the_run_that_holds_the_lock, name="workers.tasks.sync_tasks.sync_integration_products")

    assert noted(redis_) == {}


def test_a_task_run_outside_the_worker_is_not_noted(worker, heartbeat, redis_):
    heartbeat._leaves.clear()  # the API, or a test: Celery's .apply() sends the same signals

    worker.run(leave_the_work_to_the_run_that_holds_the_lock)
    worker.run(fail_with(ValueError(SECRET)))

    assert noted(redis_) == {}


def test_the_main_process_notes_a_hard_time_limit(worker, heartbeat, redis_, clock):
    heartbeat._leaves.clear()
    celeryd_after_setup.send(sender="celery@worker", instance=None, conf=None)

    class Task:
        name = A_SCHEDULED_TASK

    task_failure.send(sender=Task(), task_id="6d89e3c5", exception=TimeLimitExceeded(300))

    assert noted(redis_) == {FAILED: {A_SCHEDULED_TASK: f"{int(clock.time())} billiard.exceptions.TimeLimitExceeded"}}


def test_a_redis_that_is_away_does_not_reach_the_job(worker, redis_, caplog):
    redis_.error, ended = AWAY, []

    def body(self):
        ended.append("normally")

    with caplog.at_level(logging.WARNING, logger="workers.schedule_watch"):
        for _ in range(3):
            worker.run(body)

    assert ended == ["normally"] * 3
    lines = [record.getMessage() for record in caplog.records if record.name == "workers.schedule_watch"]
    assert lines == ["The end of a scheduled task could not be noted (ConnectionError)"]  # one in 5 minutes


class RedisWithHashes(RedisServer):
    def _answer(self, words):
        command, key, *rest = words
        if command == "HSET":
            self.kept.setdefault(key, {})[rest[0]] = rest[1]
            return b":1\r\n"
        if command == "HGETALL":
            words = [word.encode() for pair in self.kept.get(key, {}).items() for word in pair]
            return b"*%d\r\n" % len(words) + b"".join(b"$%d\r\n%s\r\n" % (len(word), word) for word in words)
        if command == "GET":
            return b"$-1\r\n" if key not in self.kept else b"$%d\r\n%s\r\n" % (len(self.kept[key]), self.kept[key])
        return super()._answer(words)


def test_worker_and_beat_do_it_with_the_real_client(worker, watch, heartbeat, monkeypatch):
    server = RedisWithHashes()
    monkeypatch.setattr(heartbeat, "settings", SimpleNamespace(REDIS_URL=server.url))
    monkeypatch.setitem(worker.app.conf, "task_time_limit", 300)  # conftest's stand-in settings have none
    try:
        worker.run(leave_the_work_to_the_run_that_holds_the_lock)
        worker.run(fail_with(ValueError(SECRET)))
        beat_init.send(sender=None)
        after_task_publish.send(sender=A_SCHEDULED_TASK, body=(), exchange="", routing_key="celery")
    finally:
        server.close()

    commands = [words for _, words in server.commands]
    assert set(server.kept[SUCCEEDED]) == set(server.kept[FAILED]) == {A_SCHEDULED_TASK}
    assert server.kept[FAILED][A_SCHEDULED_TASK].endswith(" ValueError")
    assert [["EXPIRE", key, str(watch.KEEP_FOR)] in commands for key in (SUCCEEDED, FAILED)] == [True, True]
    assert ["SET", FOUND, "{}", "EX", str(watch.KEEP_FOR)] in commands
    assert set(watch._since) == set(worker.app.conf.beat_schedule)
