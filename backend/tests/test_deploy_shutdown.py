"""
What a deploy does to the container (BUG-993, 2026-12-24): start.sh, its first process, gets SIGTERM and
passes it on; the API and the supervisor end in order, and the worker puts the jobs it does not finish
back into the queue. Before, only uvicorn got the signal, and those jobs came back 12 hours later.

Real processes. The script runs in a folder that takes the place of /app. The times that have to fit
together are checked in tests/test_r3b_worker_b_supervisor.py.
"""

import contextlib
import ctypes
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import redis
from celery import Celery

pytestmark = [pytest.mark.timeout(120), pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="Linux")]

BACKEND = Path(__file__).resolve().parents[1]
SH = shutil.which("dash") or "sh"

# The API or the supervisor: <name> <seconds it needs to end> <exit code, or -signal> [<ends by itself after>]
SERVICE = """
import os, signal, subprocess, sys, time

name, needs, code = sys.argv[1], float(sys.argv[2]), int(sys.argv[3])

def note(what):
    with open("notes", "a") as notes:
        notes.write(f"{name} {what}\\n")

def leave():
    note("ended")
    if code < 0:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    os._exit(code)

def told(*_):
    note("told")
    time.sleep(needs)
    leave()

signal.signal(signal.SIGTERM, told)
if name == "uvicorn" and os.environ.get("ORPHAN"):
    subprocess.run(["sh", "-c", "/bin/sleep 1 & echo $! > orphan"])
note(f"runs {os.getpid()}")
time.sleep(float(sys.argv[4]) if len(sys.argv) > 4 else 600)
leave()
"""


def wait_until(condition, seconds=20):
    until = time.monotonic() + seconds
    while not (found := condition()):
        assert time.monotonic() < until, "it did not happen in time"
        time.sleep(0.05)
    return found


class Container:
    """start.sh in a folder of its own; kill() ends whatever of it still runs, as the container's end does."""

    def __init__(self, folder: Path):
        self.folder, self.mark, self.script = folder, f"CONTAINER={uuid.uuid4()}", None
        text = (BACKEND / "start.sh").read_text(encoding="utf-8")
        (folder / "start.sh").write_text(text.replace("/app", str(folder)), encoding="utf-8")
        (folder / "service.py").write_text(SERVICE)
        (folder / "notes").touch()
        (folder / "bin").mkdir()
        service = f'exec "{sys.executable}" service.py'
        self.command("uvicorn", f"{service} uvicorn $UVICORN")
        self.command("sleep", '[ "$1" = 2 ] || exec /bin/sleep "$1"\nexec /bin/sleep "${PAUSE:-0.1}"')
        self.command(
            "python",
            f'[ "$2" != workers.supervisor ] || {service} supervisor 1 0\n'
            'echo "step $1" >> notes\n[ -z "$SLOW" ] || exec /bin/sleep 600',
        )

    def command(self, name, text):
        (self.folder / "bin" / name).write_text(f"#!/bin/sh\n{text}\n")
        (self.folder / "bin" / name).chmod(0o755)

    def environment(self, **more):
        path = f"{self.folder / 'bin'}:/usr/bin:/bin"
        return {"PATH": path, "PORT": "8123", **dict([self.mark.split("=")]), **more}

    def start(self, reaper=False, **more):
        libc = ctypes.CDLL(None)

        def as_in_a_container():
            # A shell starts what it runs in the background with SIGINT ignored, and that goes on to all below
            signal.signal(signal.SIGINT, signal.SIG_DFL)
            if reaper:  # a process that is no container's first one gets its descendants' orphans only when it asks
                libc.prctl(36, 1, 0, 0, 0)  # PR_SET_CHILD_SUBREAPER

        self.script = subprocess.Popen(
            [SH, "start.sh"], cwd=self.folder, env=self.environment(**more), preexec_fn=as_in_a_container
        )
        return self.script

    def notes(self):
        return (self.folder / "notes").read_text().splitlines()

    def noted(self, start, count=1):
        return sum(line.startswith(start) for line in self.notes()) >= count

    def running(self):
        for process in Path("/proc").glob("[0-9]*"):
            with contextlib.suppress(OSError):
                if self.mark.encode() in (process / "environ").read_bytes().split(b"\0"):
                    yield int(process.name)

    def kill(self):
        while left := list(self.running()):
            for pid in left:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            time.sleep(0.05)
        if self.script is not None:
            self.script.wait()


@pytest.fixture
def container(tmp_path):
    container = Container(tmp_path)
    yield container
    container.kill()


BOTH = {"REDIS_URL": "redis://127.0.0.1:1/0"}


def both_run(container):
    return container.noted("uvicorn runs") and container.noted("supervisor runs")


@pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
@pytest.mark.parametrize("needs", [0, 2])  # the supervisor needs 1 s: the API ends first, or last
def test_a_signal_reaches_both_and_the_script_ends_after_both(container, number, needs):
    script = container.start(UVICORN=f"{needs} 7", **BOTH)
    wait_until(lambda: both_run(container))

    script.send_signal(number)

    assert script.wait(20) == 7
    assert container.noted("uvicorn told") and container.noted("supervisor told")
    assert container.noted("uvicorn ended") and container.noted("supervisor ended")
    assert list(container.running()) == []


# uvicorn ends itself with the signal it got: a stop in order, which is no failure for the platform
@pytest.mark.parametrize("code, seen", [(-15, 0), (7, 7), (-9, 137)])
def test_a_second_signal_does_not_cut_the_waiting_short(container, code, seen):
    script = container.start(UVICORN=f"3 {code}", **BOTH)
    wait_until(lambda: both_run(container))

    script.send_signal(signal.SIGTERM)
    time.sleep(1.5)
    script.send_signal(signal.SIGTERM)

    assert script.wait(20) == seen
    assert container.noted("uvicorn ended") and container.noted("supervisor ended")


@pytest.mark.parametrize("after, code, seen", [(0, 3, 3), (1, 3, 3), (1, -9, 137), (1, -15, 143)])
def test_an_api_that_ends_by_itself_ends_everything_with_its_code(container, after, code, seen):
    script = container.start(UVICORN=f"0 {code} {after}", **BOTH)

    assert script.wait(20) == seen
    assert list(container.running()) == []


def test_without_redis_only_the_api_gets_the_signal(container):
    script = container.start(UVICORN="0 7")
    wait_until(lambda: container.noted("uvicorn runs"))

    script.send_signal(signal.SIGTERM)

    assert script.wait(20) == 7
    assert not container.noted("supervisor")


def test_the_api_goes_on_without_the_supervisor(container):
    script = container.start(UVICORN="0 7", **BOTH)
    wait_until(lambda: both_run(container))
    [pid] = [line.split()[2] for line in container.notes() if line.startswith("supervisor runs")]

    os.kill(int(pid), signal.SIGKILL)
    time.sleep(0.5)

    assert script.poll() is None and not container.noted("uvicorn told")
    script.send_signal(signal.SIGTERM)
    assert script.wait(20) == 7


def test_a_signal_during_the_migrations_ends_the_script(container):
    script = container.start(UVICORN="0 7", SLOW="yes", **BOTH)
    wait_until(lambda: container.noted("step"))

    script.send_signal(signal.SIGTERM)

    assert script.wait(5) == 0
    assert container.notes() == ["step init_db.py"]
    assert list(container.running()) == []


@pytest.mark.parametrize(
    "failures, last_line", [(0, "Migrations complete."), (2, "Migrations complete."), (9, "WARNING: Migration failed")]
)
def test_a_failed_migration_is_tried_three_times(container, capfd, failures, last_line):
    container.command("sleep", 'echo "pause $1" >> notes')
    count = '$(grep -c "step -m alembic" notes)'
    container.command("python", f'echo "step $*" >> notes\n[ "$2" != alembic ] || [ "{count}" -gt {failures} ]')
    script = container.start(UVICORN="0 7 0")

    assert script.wait(20) == 7  # the API starts in every case
    runs = min(failures, 2) + 1
    migrations = ["step -m alembic upgrade head", "pause 5"] * runs
    assert container.notes()[:-2] == ["step init_db.py", *migrations[:-1]]
    said = [line for line in capfd.readouterr().out.splitlines() if "igration" in line]
    assert len(said) == min(failures, 3) + 2
    assert said[-1].startswith(last_line)


def test_a_signal_before_the_api_starts_ends_the_supervisor_too(container):
    script = container.start(UVICORN="0 7", PAUSE="600", **BOTH)
    wait_until(lambda: container.noted("supervisor runs"))

    script.send_signal(signal.SIGTERM)

    assert script.wait(10) == 0
    assert container.noted("supervisor ended") and not container.noted("uvicorn")
    assert list(container.running()) == []


def test_the_script_collects_processes_whose_parent_has_died(container):
    script = container.start(reaper=True, UVICORN="0 7", ORPHAN="yes", **BOTH)
    wait_until(lambda: both_run(container))
    stat = Path("/proc") / (container.folder / "orphan").read_text().strip() / "stat"
    assert stat.read_text().rpartition(")")[2].split()[1] == str(script.pid)  # its parent is the script now

    wait_until(lambda: not stat.exists())

    assert script.poll() is None


def test_a_signal_just_before_the_supervisor_starts(container):
    container.command("rm", 'echo "step rm" >> notes\nexec /bin/sleep 1')
    script = container.start(UVICORN="0 7", **BOTH)
    wait_until(lambda: container.noted("step rm"))

    script.send_signal(signal.SIGTERM)

    assert script.wait(10) == 0
    assert not container.noted("supervisor") and not container.noted("uvicorn")
    assert list(container.running()) == []


def test_a_signal_at_any_moment_ends_all_of_it(container):
    for name in ("python", "uvicorn"):
        container.command(name, '[ "$1$2" != "-malembic" ] && [ "$1" != init_db.py ] || exit 0\nexec /bin/sleep 600')
    container.command("sleep", "exec /bin/sleep 0.1")
    for attempt in range(60):
        script = container.start(**BOTH)
        time.sleep(attempt / 1000)
        script.send_signal(signal.SIGTERM)
        # Before the script's "trap", the signal ends a process that is not a container's first one
        assert script.wait(10) in (0, -signal.SIGTERM), attempt
        wait_until(lambda: not list(container.running()), 5)


def test_a_worker_that_ignores_the_signal_is_killed(container):
    container.command("celery", 'trap "" QUIT TERM\necho "celery runs" >> notes\n/bin/sleep 600')
    short = "import workers.supervisor as it; it.END_WITHIN = 2; it.main()"
    container.command("python", f'[ "$2" != workers.supervisor ] || exec "{sys.executable}" -c "{short}"')
    script = container.start(
        **dict(os.environ) | container.environment(PYTHONPATH=str(BACKEND), UVICORN="0 -15", **BOTH)
    )
    wait_until(lambda: container.noted("celery runs", 2), 60)

    script.send_signal(signal.SIGTERM)

    assert script.wait(10) == 0
    assert list(container.running()) == []


# =====================================================================
# This app's worker, on a real Redis
# =====================================================================

WORKER_APP = """
import os, sys, time
from celery import chord
from workers.celery_app import celery_app as app

app.conf.worker_soft_shutdown_timeout = min(app.conf.worker_soft_shutdown_timeout, float(os.environ["JOBS_GET"]))

def note(what):
    with open("notes", "a") as notes:
        notes.write(f"{what}\\n")

@app.task(name="test.job")
def job(name, seconds):
    note(f"{name} starts")
    time.sleep(0 if os.environ.get("NEXT_CONTAINER") else seconds)
    note(f"{name} ends")

@app.task(name="test.all_done")
def all_done(results):
    note("chord ends")

@app.task(name="test.failed")
def failed(request, error, traceback):
    note("chord failed")

if __name__ == "__main__":
    job.apply_async(("held", 0), countdown=300)
    if sys.argv[1:] != ["held"]:
        # As a store's sync does (workers/tasks/sync_tasks.py)
        chord([job.s("long", 200), job.s("short-1", 3)])(all_done.s().on_error(failed.s()))
        job.delay("short-2", 3)
"""


@pytest.fixture
def broker():
    """A database of the test's own on the run's Redis: (its URL, a client)."""
    url = urlsplit(os.environ.get("REDIS_URL", ""))
    if url.hostname not in ("localhost", "127.0.0.1"):
        pytest.skip("no local Redis")
    own = url._replace(path="/13").geturl()
    client = redis.Redis.from_url(own, socket_connect_timeout=2)
    try:
        if client.dbsize():
            pytest.skip("database 13 is in use")
    except redis.RedisError:
        pytest.skip("Redis does not answer")
    yield own, client
    client.flushdb()
    client.close()


@pytest.fixture
def run_worker(container, broker):
    """Starts the container with this app's worker, and sends it the jobs: (the script, its environment)."""

    def run(*jobs, seconds):
        more = dict(os.environ) | container.environment(
            REDIS_URL=broker[0], UVICORN="0 0", PYTHONPATH=f"{container.folder}:{BACKEND}", JOBS_GET=str(seconds)
        )
        (container.folder / "stop_app.py").write_text(WORKER_APP)
        container.command(
            "celery",
            f'[ "$3" != beat ] || exec /bin/sleep 600\nshift 2\nexec "{sys.executable}" -m celery -A stop_app "$@"',
        )
        container.command("python", f'[ "$2" != workers.supervisor ] || exec "{sys.executable}" "$@"')
        script = container.start(**more)
        subprocess.run([sys.executable, "stop_app.py", *jobs], cwd=container.folder, env=more, check=True, timeout=60)
        return script, more

    return run


def in_the_queue(client):
    return sorted(json.loads(message)["headers"]["argsrepr"] for message in client.lrange("celery", 0, -1))


def test_a_job_that_a_deploy_cuts_off_goes_on_in_the_next_worker(container, broker, run_worker):
    url, client = broker
    script, more = run_worker(seconds=5)
    sender = Celery(broker=url, set_as_current=False)
    wait_until(lambda: all(container.noted(f"{name} starts") for name in ("long", "short-1", "short-2")), 60)
    wait_until(lambda: client.hlen("unacked") == 4)
    late = [f"late-{number}" for number in range(40)]

    told = time.monotonic()
    script.send_signal(signal.SIGTERM)
    for name in late:  # the worker still reads the queue when it is told to end
        sender.send_task("test.job", (name, 0))
        time.sleep(0.05)
    assert script.wait(40) == 0
    print(f"ended after {time.monotonic() - told:.1f} s")
    container.kill()

    waiting = in_the_queue(client)
    print(f"in the queue: {waiting}; notes: {container.notes()}")
    assert client.hlen("unacked") == 0
    assert [name for name in waiting if "late" not in name] == ["('held', 0)", "('long', 200)"]
    assert container.noted("short-1 ends") and container.noted("short-2 ends") and not container.noted("long ends")

    began = time.monotonic()
    worker = subprocess.Popen(
        ["bin/celery", "-A", "workers.celery_app", "worker", "--without-gossip", "--without-mingle", "-Q", "celery"],
        cwd=container.folder,
        env=more | {"NEXT_CONTAINER": "yes"},
    )
    try:
        wait_until(lambda: container.noted("chord ends") and container.noted("late", 80), 30)
        print(f"done by the next worker after {time.monotonic() - began:.1f} s")
    finally:
        container.kill()
        worker.wait()
    assert sorted(line for line in container.notes() if "starts" in line) == sorted(
        f"{name} starts" for name in ("long", "long", "short-1", "short-2", *late)
    )
    assert [line for line in container.notes() if "chord" in line] == ["chord ends"]


def test_a_worker_without_a_running_job_ends_at_once(container, broker, run_worker):
    _, client = broker
    script, _ = run_worker("held", seconds=20)
    wait_until(lambda: client.hlen("unacked") == 1, 60)

    script.send_signal(signal.SIGTERM)

    assert script.wait(15) == 0
    assert client.hlen("unacked") == 0 and in_the_queue(client) == ["('held', 0)"]
