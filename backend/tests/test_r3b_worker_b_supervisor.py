"""
A worker or beat that ends, or that lives on and does nothing, is started again (BUG-939, 2026-12-23).

start.sh started both in the background of the API's container and nobody looked after them. On
staging the worker's process lived on for 42 days without taking a job, so starting again only what
ends would not have helped: workers/supervisor.py also reads the marks the two leave in Redis
(workers/heartbeat.py) and replaces the one whose mark stands still.

Here its rules, with a clock that the test moves and processes that are none. That a healthy worker
can never look stuck rests on two facts of the code, which are checked at the end: no task may run
for longer than a third of the limit, and beat sends jobs at least every 5 minutes.
tests/test_r3b_worker_b_processes.py runs the supervisor with real processes.
"""

import ast
import importlib
import logging
import re
import signal
import sys
import tomllib
import types
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parents[1]
MINUTE = 60


class FakeProcess:
    """The worker's or beat's process as the supervisor sees it, with the pool children in its group."""

    def __init__(self, pid):
        self.pid = pid
        self.code = None
        self.children = 4
        self.obeys = True  # ends on SIGTERM, its children with it
        self.dies = True  # so does SIGKILL
        self.got = []

    def ends(self, code, children=0):
        self.code, self.children = code, children

    def poll(self):
        return self.code

    def group_runs(self):
        return self.code is None or self.children > 0

    def terminate(self):
        self.send_signal(signal.SIGTERM)

    def send_signal(self, number):
        self.got.append(number.name)
        if self.obeys:
            self.ends(0)

    def kill_group(self):
        self.got.append("SIGKILL")
        if self.dies:
            self.ends(-9 if self.code is None else self.code)


class World:
    """What is around the supervisor: a clock, Redis with the two marks, and the processes it starts."""

    def __init__(self, module):
        self.now = 5000.0
        self.redis_answers = True
        self.beat_sends = self.worker_takes = True
        self.jobs_sent = self.jobs_taken = 0
        self.started = []  # (when, "worker" or "beat", the process)
        self.reports = []
        self.start_error = None
        self.supervisor = module.Supervisor(
            start=self.start,
            clock=lambda: self.now,
            sleep=self.sleep,
            read_marks=self.read_marks,
            report=lambda name, minutes: self.reports.append((name, minutes)),
        )
        self.commands = module.COMMANDS

    def start(self, command):
        if self.start_error is not None:
            raise self.start_error
        name = next(name for name, words in self.commands.items() if words == command)
        others = [process for _, started, process in self.started if started == name]
        assert not any(process.group_runs() for process in others), f"a second {name} while the first one runs"
        process = FakeProcess(pid=100 + len(self.started))
        self.started.append((self.now, name, process))
        return process

    def read_marks(self):
        return SimpleNamespace(worker=str(self.jobs_taken), beat=str(self.jobs_sent)) if self.redis_answers else None

    def sleep(self, seconds):
        """Time passes. Every 5 minutes beat sends a job, and the worker takes it."""
        before, self.now = self.now, self.now + seconds
        if self.now // (5 * MINUTE) > before // (5 * MINUTE) and self.beat_sends and self.redis_answers:
            self.jobs_sent += 1
            self.jobs_taken += self.worker_takes

    def passes(self, seconds):
        until = self.now + seconds
        while self.now < until:
            self.supervisor.round()
            self.sleep(1)

    def process(self, name):
        """The one that was started last."""
        return [process for _, started, process in self.started if started == name][-1]

    def starts(self, name):
        return [when for when, started, _ in self.started if started == name]


@pytest.fixture
def module(mock_core_config, monkeypatch):
    module = importlib.import_module("workers.supervisor")
    settings = SimpleNamespace(CELERY_TASK_TIME_LIMIT=300, ENVIRONMENT="staging")
    monkeypatch.setattr(module, "settings", settings)
    return module


@pytest.fixture
def world(module):
    return World(module)


def lines(caplog, level=logging.INFO):
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "workers.supervisor" and record.levelno >= level
    ]


# =====================================================================
# It starts both, and starts again what ends
# =====================================================================


def test_it_starts_the_worker_and_beat_once(world, caplog):
    with caplog.at_level(logging.INFO, logger="workers.supervisor"):
        world.passes(2)

    assert [(when, name) for when, name, _ in world.started] == [(5000.0, "worker"), (5000.0, "beat")]
    assert lines(caplog) == ["Celery worker started (pid 100)", "Celery beat started (pid 101)"]


def test_one_that_ends_is_started_again_after_5_seconds(world, caplog):
    world.passes(10 * MINUTE)
    with caplog.at_level(logging.INFO, logger="workers.supervisor"):
        world.process("beat").ends(1)
        ended = world.now
        world.passes(MINUTE)

    assert world.starts("beat")[1:] == [ended + 5]
    assert len(world.starts("worker")) == 1
    assert lines(caplog) == ["Celery beat ended (exit code 1) after 600 s", "Celery beat started (pid 102)"]


def test_one_that_keeps_ending_waits_longer_each_time_but_at_most_a_minute(world):
    waits = []
    for _ in range(7):
        world.passes(20)  # it runs for less than a minute
        world.process("worker").ends(1)
        ended, starts = world.now, len(world.starts("worker"))
        while len(world.starts("worker")) == starts:
            world.passes(1)
        waits.append(world.starts("worker")[-1] - ended)

    assert waits == [5, 10, 20, 40, 60, 60, 60]

    world.passes(5 * MINUTE)  # this one ran well
    world.process("worker").ends(1)
    ended = world.now
    world.passes(MINUTE)
    assert world.starts("worker")[-1] == ended + 5


@pytest.mark.parametrize(
    ("code", "how"),
    [(0, "exit code 0"), (1, "exit code 1"), (-9, "signal SIGKILL"), (-11, "signal SIGSEGV"), (-99, "signal 99")],
)
def test_the_line_says_how_it_ended(world, caplog, code, how):
    world.passes(2)
    with caplog.at_level(logging.INFO, logger="workers.supervisor"):
        world.process("worker").ends(code)
        world.passes(1)

    assert lines(caplog) == [f"Celery worker ended ({how}) after 2 s"]


def test_no_second_worker_while_the_first_one_s_children_live(world, caplog):
    world.passes(2)
    first = world.process("worker")
    first.ends(-9, children=4)  # the kernel killed the main process: its pool children live on
    first.dies = False  # and are slow to die

    with caplog.at_level(logging.INFO, logger="workers.supervisor"):
        world.passes(30)
    assert "SIGKILL" in first.got
    assert len(world.starts("worker")) == 1  # World.start would have refused a second one, too
    assert lines(caplog) == ["Celery worker ended (signal SIGKILL) after 2 s"]  # said once

    first.ends(-9)
    world.passes(10)
    assert len(world.starts("worker")) == 2


def test_one_that_cannot_be_started_is_tried_again(world, caplog):
    world.start_error = OSError("Resource temporarily unavailable: /secret/path")
    with caplog.at_level(logging.INFO, logger="workers.supervisor"):
        world.passes(16)  # tries at 0, 5 and 15 s

    failed = ["Celery worker could not be started (OSError)", "Celery beat could not be started (OSError)"]
    assert lines(caplog) == failed * 3
    world.start_error = None
    world.passes(21)
    assert [name for _, name, _ in world.started] == ["worker", "beat"]


# =====================================================================
# One that lives and does nothing
# =====================================================================


def test_a_worker_that_takes_no_job_is_replaced(world, caplog):
    world.passes(20 * MINUTE)
    stuck = world.process("worker")
    stuck.obeys = False  # a stuck worker does not react to SIGTERM
    world.worker_takes = False
    with caplog.at_level(logging.INFO, logger="workers.supervisor"):
        world.passes(10 * MINUTE)
        assert stuck.got == [] and lines(caplog) == []  # its last job was up to 5 minutes before

        world.passes(8 * MINUTE)

    assert stuck.got[0] == "SIGTERM" and set(stuck.got[1:]) == {"SIGKILL"}
    assert len(world.starts("worker")) == 2 and len(world.starts("beat")) == 1
    [error] = lines(caplog, logging.ERROR)
    assert error.startswith("Celery worker is stuck: it has taken no job for 15 minutes")
    assert lines(caplog)[1:] == [
        "Celery worker ended (signal SIGKILL) after 1951 s",
        "Celery worker started (pid 102)",
    ]
    assert world.reports == [("worker", 15)]


def test_it_is_killed_30_seconds_after_sigterm(world):
    world.passes(2)
    stuck = world.process("worker")
    stuck.obeys = stuck.dies = False
    world.worker_takes = False
    while "SIGTERM" not in stuck.got:
        world.passes(1)
    told = world.now
    while "SIGKILL" not in stuck.got:
        world.passes(1)

    assert 29 <= world.now - told <= 31
    world.passes(10 * MINUTE)
    assert stuck.got.count("SIGTERM") == 1 and len(world.starts("worker")) == 1


def test_beat_that_sends_no_job_is_replaced_and_the_worker_is_not_blamed(world, caplog):
    world.passes(20 * MINUTE)
    world.beat_sends = False  # so the worker takes none either
    with caplog.at_level(logging.INFO, logger="workers.supervisor"):
        world.passes(18 * MINUTE)

    assert len(world.starts("beat")) == 2 and len(world.starts("worker")) == 1
    [error] = lines(caplog, logging.ERROR)
    assert error.startswith("Celery beat is stuck: it has sent no job for 15 minutes")
    assert world.reports == [("beat", 15)]


def test_a_working_pair_is_left_alone(world):
    world.passes(3 * 3600)

    assert len(world.started) == 2
    assert world.reports == []


def test_a_busy_worker_is_left_alone(world, module):
    # All four of its processes run tasks of 5 minutes, the longest there may be: its mark changes that
    # rarely, while beat goes on sending.
    world.worker_takes = False
    for _ in range(12):
        world.passes(5 * MINUTE)
        world.jobs_taken += 1

    assert len(world.started) == 2


def test_one_job_that_beat_sent_is_not_enough_to_blame_the_worker(world):
    world.worker_takes = False
    world.passes(6 * MINUTE)
    world.beat_sends = False  # it has sent one job, perhaps two
    world.passes(9 * MINUTE)
    assert len(world.started) == 2

    world.passes(2 * 3600)
    assert len(world.starts("worker")) == 1 and len(world.starts("beat")) > 2


def test_nobody_is_judged_while_redis_does_not_answer(world):
    world.passes(20 * MINUTE)
    world.redis_answers = False
    world.passes(5 * 3600)
    assert len(world.started) == 2

    # Redis is back, but the worker did not come back with it: it gets the whole time again
    world.redis_answers, world.worker_takes = True, False
    world.passes(14 * MINUTE)
    assert len(world.started) == 2
    world.passes(3 * MINUTE)
    assert len(world.starts("worker")) == 2


def test_a_redis_that_fails_once_starts_the_count_again(world):
    world.worker_takes = False
    for _ in range(10):
        world.passes(13 * MINUTE)
        world.redis_answers = False
        world.passes(MINUTE)
        world.redis_answers = True

    assert len(world.started) == 2


def test_a_worker_just_started_gets_the_whole_time(world):
    world.worker_takes = False
    world.passes(12 * MINUTE)
    world.process("worker").ends(1)
    world.passes(13 * MINUTE)
    assert world.process("worker").got == []

    world.passes(4 * MINUTE)
    assert len(world.starts("worker")) == 3


def test_what_beat_sent_before_a_worker_started_does_not_count_against_it(world):
    world.worker_takes = False
    while len(world.starts("worker")) < 2:  # the first one took none of beat's jobs, and is replaced
        world.passes(MINUTE)
    world.beat_sends = False
    world.passes(20 * MINUTE)

    assert len(world.starts("worker")) == 2 and len(world.starts("beat")) == 2


def test_what_beat_sent_before_an_outage_does_not_count_against_the_worker(world):
    world.worker_takes = False
    world.passes(12 * MINUTE)
    world.redis_answers = False
    world.passes(2 * MINUTE)
    world.redis_answers, world.beat_sends = True, False
    world.passes(20 * MINUTE)

    assert len(world.starts("worker")) == 1 and len(world.starts("beat")) == 2


def test_time_in_which_the_supervisor_did_not_look_does_not_count(world):
    # The container was frozen for two hours: nobody took or sent a job, and nobody is stuck.
    world.passes(20 * MINUTE)
    world.now += 2 * 3600
    world.passes(3 * MINUTE)

    assert len(world.started) == 2


def test_marks_that_were_there_before_say_nothing(world):
    # The marks of the container before this one, days old: beat's first job comes within 5 minutes.
    world.jobs_sent = world.jobs_taken = 77
    world.passes(3 * 3600)

    assert len(world.started) == 2


def test_the_owner_is_told_at_most_once_an_hour(world):
    world.worker_takes = False
    told = []
    for _ in range(4 * 60):
        world.passes(MINUTE)
        if len(world.reports) > len(told):
            told.append(world.now)

    assert len(world.starts("worker")) >= 13  # replaced about every 16 minutes in 4 hours
    assert 3 <= len(told) <= 4
    assert all(later - earlier >= 3600 for earlier, later in pairwise(told))


@pytest.mark.parametrize(("task_limit", "seconds"), [(300, 900), (60, 900), (600, 1800)])
def test_the_limit_is_three_times_the_longest_task(module, task_limit, seconds):
    module.settings.CELERY_TASK_TIME_LIMIT = task_limit

    assert World(module).supervisor.limit == seconds


# =====================================================================
# The supervisor goes on, and ends when it is told to
# =====================================================================


def test_an_error_in_one_round_is_logged_by_its_type_and_the_loop_goes_on(world, module, caplog):
    def fails():
        raise RuntimeError("the text names redis://:s3cret@cache.internal")

    world.supervisor._read_marks = fails
    with caplog.at_level(logging.INFO, logger="workers.supervisor"):
        world.passes(2)
        world.process("worker").ends(1)
        world.passes(10)

    [error] = lines(caplog, logging.ERROR)
    assert "RuntimeError" in error and "s3cret" not in caplog.text
    assert len(world.starts("worker")) == 2


def test_an_error_about_one_of_them_does_not_keep_the_other_one_down(world, caplog):
    world.passes(2)

    def fails():
        raise PermissionError("no")

    world.process("worker").poll = fails
    world.process("beat").ends(1)
    with caplog.at_level(logging.INFO, logger="workers.supervisor"):
        world.passes(10)

    assert len(world.starts("beat")) == 2
    assert "PermissionError" in caplog.text


def run_until_told(world, after, ends_after):
    """run() from its start; SIGTERM comes `after` seconds later, and both end `ends_after` seconds after it."""
    sleep, begun = world.sleep, world.now

    def sleep_and_look(seconds):
        sleep(seconds)
        if world.now - begun >= after:
            world.supervisor.end()
        if ends_after is not None and world.now - begun >= after + ends_after:
            for _, _, process in world.started:
                process.ends(0)
        assert world.now - begun < after + 60, "it does not end"

    world.supervisor._sleep = sleep_and_look
    world.supervisor.run()
    return world.now - begun - after


def test_told_to_end_it_passes_that_on_and_ends_with_them(world, caplog):
    start = world.start

    def start_slow(command):
        process = start(command)
        process.obeys = False  # not at once
        return process

    world.supervisor._start_process = start_slow
    with caplog.at_level(logging.INFO, logger="workers.supervisor"):
        took = run_until_told(world, after=10, ends_after=8)

    assert [process.got for _, _, process in world.started] == [["SIGQUIT"], ["SIGTERM"]]
    assert 8 <= took <= 10
    assert [line for line in lines(caplog) if "ended" in line] == [
        "Celery worker ended (exit code 0) after 18 s",
        "Celery beat ended (exit code 0) after 18 s",
    ]


def test_after_45_seconds_it_kills_what_is_left(world):
    start = world.start

    def start_deaf(command):
        process = start(command)
        process.obeys = False
        return process

    world.supervisor._start_process = start_deaf
    took = run_until_told(world, after=10, ends_after=None)

    assert [process.got for _, _, process in world.started] == [["SIGQUIT", "SIGKILL"], ["SIGTERM", "SIGKILL"]]
    assert 45 <= took <= 47


def test_told_to_end_it_starts_nothing_more(world):
    world.passes(2)
    world.process("beat").ends(1)
    world.supervisor.end()
    world.supervisor.run()

    assert [name for _, name, _ in world.started] == ["worker", "beat"]
    assert world.process("worker").got == ["SIGQUIT"]


# =====================================================================
# What the owner is told
# =====================================================================


@pytest.fixture
def alerting(monkeypatch):
    """core.alerting as a stand-in that notes what it is asked to send."""
    alerting = types.ModuleType("core.alerting")
    alerting.AlertSeverity = SimpleNamespace(ERROR="error")
    alerting.sent = []

    async def send_alert(**message):
        alerting.sent.append(message)
        return {"slack": False, "email": False}

    alerting.send_alert = send_alert
    monkeypatch.setitem(sys.modules, "core.alerting", alerting)
    return alerting


def test_the_message_names_the_process_the_environment_and_the_minutes(module, alerting):
    module.report_restart("worker", 17).join(30)

    [message] = alerting.sent
    assert message["title"] == "Celery worker restarted"
    assert "staging" in message["message"] and "17 minutes" in message["message"]
    assert "://" not in str(message)


def test_a_message_that_cannot_be_sent_is_logged_by_its_type(module, alerting, caplog):
    async def fails(**message):
        raise RuntimeError("https://hooks.slack.com/services/T000/B000/secret")

    alerting.send_alert = fails
    with caplog.at_level(logging.INFO, logger="workers.supervisor"):
        module.report_restart("beat", 15).join(30)

    [error] = lines(caplog, logging.ERROR)
    assert "RuntimeError" in error and "hooks.slack.com" not in caplog.text


# =====================================================================
# The facts the limit rests on
# =====================================================================


def task_time_limits() -> dict[str, object]:
    """Every hard time limit in the code of the tasks and of what sends them: its place and its value,
    a number or the code that gives one."""
    found = {}
    for folder in ("workers", "services", "api"):
        for path in sorted((BACKEND / folder).rglob("*.py")):
            code = path.read_text(encoding="utf-8")
            for node in ast.walk(ast.parse(code)) if "time_limit" in code else ():
                given = []
                if isinstance(node, ast.keyword):  # @celery_app.task(time_limit=...), .apply_async(time_limit=...)
                    given = [(node.arg, node.value)]
                elif isinstance(node, ast.Dict):  # the "options" of a beat entry
                    given = [(getattr(key, "value", None), value) for key, value in zip(node.keys, node.values)]
                for name, value in given:
                    if name in ("time_limit", "task_time_limit"):
                        limit = value.value if isinstance(value, ast.Constant) else ast.unparse(value)
                        found[f"{path.relative_to(BACKEND)}:{value.lineno}"] = limit
    return found


def test_no_task_may_run_for_longer_than_a_third_of_the_limit(module):
    # The mark changes when a task starts or ends. With one that may run for longer, a healthy worker whose
    # processes are all busy could look stuck: raise the limit in workers/supervisor.py together with the task's.
    limits = task_time_limits()

    # The app's own, for every task without one: the supervisor's limit is at least three times as long
    app_s = [place for place, limit in limits.items() if limit == "settings.CELERY_TASK_TIME_LIMIT"]
    assert [place.split(":")[0] for place in app_s] == ["workers/celery_app.py"]
    others = {place: limit for place, limit in limits.items() if place not in app_s}
    assert len(others) >= 4
    assert {place: limit for place, limit in others.items() if not isinstance(limit, int) or limit > 900 / 3} == {}


@pytest.fixture
def celery_app(mock_core_config):
    # When this is the first import of workers.celery_app in the run, conftest's stand-in
    # settings are the ones it reads: give them a URL Celery can parse. Nothing connects to it.
    mock_core_config.settings.REDIS_URL = "redis://localhost:6379/15"
    return importlib.import_module("workers.celery_app").celery_app


def longest_gap(schedule) -> float:
    """The longest time without a run of a crontab in two days, in seconds."""
    first = datetime(2026, 12, 23, tzinfo=UTC)
    due = [
        moment
        for moment in (first + timedelta(minutes=number) for number in range(2 * 24 * 60))
        if moment.minute in schedule.minute
        and moment.hour in schedule.hour
        and moment.isoweekday() % 7 in schedule.day_of_week
        and moment.day in schedule.day_of_month
        and moment.month in schedule.month_of_year
    ]
    last = first + timedelta(days=2)
    return max((later - earlier).total_seconds() for earlier, later in pairwise([first, *due, last]))


def test_beat_sends_a_job_at_least_every_5_minutes_that_the_worker_takes(module, celery_app):
    # Without one, a healthy beat could look stuck, and nobody would notice a stuck worker for longer.
    worker = module.COMMANDS["worker"]
    taken = worker[worker.index("-Q") + 1].split(",")
    often = [
        name
        for name, entry in celery_app.conf.beat_schedule.items()
        if entry["options"].get("queue") in taken and longest_gap(entry["schedule"]) <= 5 * MINUTE
    ]

    assert often


def test_the_worker_takes_every_queue(module, celery_app):
    worker = module.COMMANDS["worker"]

    assert set(worker[worker.index("-Q") + 1].split(",")) == {queue.name for queue in celery_app.conf.task_queues}


def test_a_deploy_leaves_enough_time_for_all_of_it(module, celery_app):
    # The sum is in workers/supervisor.py (BUG-993)
    with open(BACKEND / "railway.toml", "rb") as file:
        given = tomllib.load(file)["deploy"]["drainingSeconds"]
    [api] = re.findall(r"--timeout-graceful-shutdown (\d+)", (BACKEND / "start.sh").read_text(encoding="utf-8"))
    jobs = celery_app.conf.worker_soft_shutdown_timeout

    assert jobs >= 10
    assert jobs + 15 <= module.END_WITHIN
    assert max(module.END_WITHIN, int(api)) + 10 <= given


def test_sigterm_and_sigint_both_end_it(module, monkeypatch):
    handled = {}
    monkeypatch.setattr(module.signal, "signal", lambda number, handler: handled.__setitem__(number, handler))
    monkeypatch.setattr(module.Supervisor, "run", lambda supervisor: handled.__setitem__("ran", supervisor))

    module.main()

    assert set(handled) == {signal.SIGTERM, signal.SIGINT, signal.SIGQUIT, "ran"}
    assert handled["ran"].ending is False
    handled[signal.SIGTERM](signal.SIGTERM, None)
    assert handled["ran"].ending is True
