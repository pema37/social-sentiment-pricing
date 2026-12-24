"""
The supervisor with real processes (BUG-939, 2026-12-23): what stand-ins cannot show about sessions,
process groups, signals and exit codes, and that nothing is left running.

tests/test_r3b_worker_b_supervisor.py has the supervisor's rules. Here the worker is a script that
ignores SIGTERM, as a stuck one does, and has a child, as a worker has its pool; beat is one that
ends at once. The supervisor's clock belongs to the test, so that 15 minutes pass in a moment; what
the processes themselves need is waited for as long as it takes (pytest's own limit stops a hang).
"""

import contextlib
import importlib
import json
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.timeout(300)  # a few interpreters start here, on a machine that may be busy

BACKEND = Path(__file__).resolve().parents[1]

DEAF_WITH_A_CHILD = """
import os, signal, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = os.fork()
if child:
    with open(sys.argv[1], "a") as notes:
        notes.write(f"{os.getpid()} {child}\\n")
time.sleep(600)
"""


def state(pid: int) -> str:
    """As ps shows it: "" when there is no such process, "Z" when it has ended and nobody has collected it (a zombie)."""
    return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()


def runs(pid: int) -> bool:
    """Not when it has ended, nor when it is just ending (macOS adds an E then)."""
    shown = state(pid)
    return shown != "" and not set(shown) & set("ZXE")


@pytest.fixture
def module(mock_core_config, monkeypatch):
    module = importlib.import_module("workers.supervisor")
    monkeypatch.setattr(module, "settings", SimpleNamespace(CELERY_TASK_TIME_LIMIT=300, ENVIRONMENT="test"))
    return module


@pytest.fixture
def start(module):
    """Process, noting what it starts: whatever a failed test leaves is killed."""
    started = []

    def start(command):
        started.append(module.Process(command))
        return started[-1]

    yield start
    for process in started:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        process.kill()  # should it have no group of its own
        process.wait()


def test_a_deaf_worker_is_killed_with_its_child_and_replaced(module, start, monkeypatch, tmp_path, caplog):
    notes = tmp_path / "notes"
    notes.touch()
    monkeypatch.setitem(module.COMMANDS, "worker", [sys.executable, "-c", DEAF_WITH_A_CHILD, str(notes)])
    monkeypatch.setitem(module.COMMANDS, "beat", [sys.executable, "-c", "raise SystemExit(3)"])
    world = SimpleNamespace(now=0.0, looks=0)

    def sleep(seconds):
        world.now += seconds
        time.sleep(0.01)

    def read_marks():
        world.looks += 1  # beat's mark changes from look to look, the worker's never
        return SimpleNamespace(worker="1", beat=str(world.looks))

    supervisor = module.Supervisor(
        start=start, clock=lambda: world.now, sleep=sleep, read_marks=read_marks, report=lambda *told: None
    )

    def workers():
        """[main process, its child] of each worker that has come up."""
        written = notes.read_text().split("\n")[:-1]  # without the line that is just being written, if any
        return [[int(pid) for pid in line.split()] for line in written]

    def rounds_until(condition, step):
        supervisor.round()
        while not condition():
            sleep(step)
            supervisor.round()

    with caplog.at_level(logging.INFO, logger="workers.supervisor"):
        rounds_until(workers, step=0)  # the clock stands still while a real process comes up
        [first] = workers()
        assert all(runs(pid) for pid in first)

        rounds_until(lambda: "Celery worker is stuck" in caplog.text, step=30)
        assert world.now >= 900
        for _ in range(3):  # SIGTERM has no effect on it
            sleep(9)
            supervisor.round()
        assert all(runs(pid) for pid in first)

        rounds_until(lambda: "Celery worker ended (signal SIGKILL)" in caplog.text, step=1)
        rounds_until(lambda: supervisor.worker.process is None, step=0)
        assert not any(runs(pid) for pid in first)

        sleep(5)
        rounds_until(lambda: len(workers()) == 2, step=0)
        second = workers()[1]
        assert all(runs(pid) for pid in second)

        supervisor.end()
        supervisor.run()

    while any(runs(pid) for pid in second):  # it has just been sent SIGKILL
        time.sleep(0.01)
    assert "Celery beat ended (exit code 3)" in caplog.text


def test_a_child_that_outlives_its_worker_is_killed_before_the_next_one_starts(module, start, tmp_path):
    notes = tmp_path / "notes"
    leaves_a_child = DEAF_WITH_A_CHILD.replace("time.sleep(600)", "if not child: time.sleep(600)")
    process = start([sys.executable, "-c", leaves_a_child, str(notes)])
    service = module.Service("worker", [], process)
    supervisor = module.Supervisor()
    while process.poll() is None:
        time.sleep(0.01)
    child = int(notes.read_text().split()[1])

    assert process.group_runs() and runs(child)
    while not supervisor._has_ended(service, now=0):
        time.sleep(0.01)
    assert not runs(child)


def test_a_group_of_which_only_zombies_are_left_does_not_run(module, start):
    process = start([sys.executable, "-c", "pass"])
    while state(process.pid)[:1] != "Z":  # it ends, and nobody collects it
        time.sleep(0.01)

    assert not process.group_runs()
    assert process.poll() == 0


def test_linux_tells_zombies_by_their_state(module, start, monkeypatch, tmp_path):
    # Its killpg() succeeds for a group of zombies: a killed worker's children, should the container's
    # first process (start.sh's shell) not have collected them, would keep the next worker from starting for ever.
    process = start([sys.executable, "-c", "import time; time.sleep(600)"])
    monkeypatch.setattr(module, "PROC", tmp_path)

    def proc(states):
        for pid, state in states.items():
            (tmp_path / pid).mkdir(exist_ok=True)
            (tmp_path / pid / "stat").write_text(state)

    proc(
        {
            "self": "1 (python) S 0 1 1 0",
            "7": "7 (sh) S 0 7 7 0",
            "501": f"501 (celery) Z 1 {process.pid} {process.pid} 0",
            "502": f"502 (a) S 1 name) Z 1 {process.pid} {process.pid} 0",
        }
    )
    assert not process.group_runs()

    proc({"501": f"501 (celery) D 1 {process.pid} {process.pid} 0"})
    assert process.group_runs()


def test_python_m_workers_supervisor(tmp_path):
    """As start.sh runs it, with a stand-in for the celery command, and a Redis that is not there."""
    notes = tmp_path / "notes"
    notes.mkdir()
    celery = tmp_path / "bin" / "celery"
    celery.parent.mkdir()
    celery.write_text(f'#!/bin/sh\ncd "{notes}"\necho "$$ $*" > "$3.new" && mv "$3.new" "$3"\nexec sleep 600\n')
    celery.chmod(0o755)
    inherited = {name: os.environ[name] for name in ("HOME", "LANG", "LD_LIBRARY_PATH") if name in os.environ}
    environment = inherited | {
        "PATH": f"{celery.parent}:{os.environ['PATH']}",
        "PYTHONPATH": str(BACKEND),
        "PYTHONDONTWRITEBYTECODE": "1",
        "DATABASE_URL": "postgresql://nobody:nothing@127.0.0.1:1/none",
        "JWT_SECRET_KEY": "supervisor-test-jwt-secret-32-chars-min",
        "ENCRYPTION_KEY": "dGVzdC1mZXJuZXQta2V5LW5vdC1mb3ItcHJvZC0wMDE=",
        "REDIS_URL": "redis://:s3cret@127.0.0.1:1/0",
        "ENVIRONMENT": "test",
        "LOG_FORMAT": "json",
    }
    supervisor = subprocess.Popen(
        [sys.executable, "-m", "workers.supervisor"],
        cwd=tmp_path,
        env=environment,
        stdout=subprocess.PIPE,
        text=True,
        preexec_fn=lambda: signal.signal(signal.SIGQUIT, signal.SIG_IGN),  # as a shell does with "&"
    )
    try:
        while not ((notes / "worker").exists() and (notes / "beat").exists()):
            assert supervisor.poll() is None, supervisor.stdout.read()
            time.sleep(0.05)
        started = {name: (notes / name).read_text().split() for name in ("worker", "beat")}
        assert supervisor.poll() is None
    finally:
        supervisor.terminate()
        output = supervisor.communicate()[0]

    assert supervisor.returncode == 0
    assert started["worker"][1:] == ["-A", "workers.celery_app", "worker", *started["worker"][4:]]
    assert started["beat"][1:] == ["-A", "workers.celery_app", "beat", "--loglevel=info"]
    assert not any(runs(int(words[0])) for words in started.values())
    said = [json.loads(line) for line in output.splitlines()]
    assert {line["logger"] for line in said} == {"workers.supervisor", "workers.heartbeat"}
    events = [line["event"] for line in said if line["logger"] == "workers.supervisor"]
    for name, ended_by in (("worker", "SIGQUIT"), ("beat", "SIGTERM")):
        assert f"Celery {name} started (pid {started[name][0]})" in events
        assert any(event.startswith(f"Celery {name} ended (signal {ended_by})") for event in events)
    assert "s3cret" not in output and "127.0.0.1" not in output
