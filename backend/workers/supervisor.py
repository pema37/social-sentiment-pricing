"""
FILE: backend/workers/supervisor.py

Runs the Celery worker and beat next to the API, and starts them again when they end or get stuck
(BUG-939, 2026-12-23). start.sh starts it in the background:

    python -m workers.supervisor

Until then start.sh started both itself and nobody looked after them. On staging the worker's process
lived on for 42 days in which it took no job, so that a process lives says nothing. Once a minute the
supervisor reads the marks the two leave in Redis (workers/heartbeat.py), and judges by what it has
seen itself, on its own clock:

  * beat is stuck when its mark has not changed for `limit` seconds;
  * the worker is stuck when its mark has not changed for `limit` seconds and beat's has, at least twice.

While Redis does not answer nobody is judged: both try to reach it for as long as it takes, and get
the whole time again once it is back. A worker that is only busy never looks stuck: no task may run for
longer than a third of the limit, and beat sends jobs every 5 minutes (tests/test_r3b_worker_b_supervisor.py
checks both).

There is never a second worker or beat while anything of the first one runs: a second beat would send
every job twice. For the same reason the supervisor must not end while the two live: nothing starts it again.
"""

import asyncio
import contextlib
import logging
import math
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from core.config import settings
from core.logging import configure_logging
from workers import heartbeat

logger = logging.getLogger("workers.supervisor")  # __name__ is "__main__" with python -m

# The queues take turns: their order after -Q gives none of them priority.
COMMANDS = {
    "worker": [
        "celery", "-A", "workers.celery_app", "worker",
        "--loglevel=info", "--concurrency=4", "--without-gossip", "--without-mingle",
        "-Q", "sync,sentiment,celery",
    ],
    "beat": ["celery", "-A", "workers.celery_app", "beat", "--loglevel=info"],
}  # fmt: skip

# All in seconds
ROUND_EVERY = 1
LOOK_EVERY = 60  # at the marks
KILL_AFTER = 30  # a stuck process that SIGTERM did not end
FIRST_WAIT, LONGEST_WAIT = 5, 60  # before one that has ended is started again: twice as long each time
SHORT_RUN = 60  # as long as it runs for less than this
REPORT_EVERY = 3600

# When the container is told to stop, all of it has to end within the 60 s of railway.toml's
# drainingSeconds, or a job is cut off and comes back only after CELERY_VISIBILITY_TIMEOUT (BUG-993):
#    1 s  until the supervisor's loop sees the signal, which start.sh passes on (some seconds
#         more while Redis does not answer: TIME_LIMIT in workers/heartbeat.py)
#   30 s  for the jobs that run (worker_soft_shutdown_timeout in workers/celery_app.py)
#   15 s  for the worker to put the others back into the queue, and to end
# END_WITHIN is the last two together; then what is left is killed. The API ends in the same time:
# 30 s for open requests, streams and WebSockets (--timeout-graceful-shutdown in start.sh).
END_WITHIN = 45

PROC = Path("/proc")
SIGNALS = {number.value: number.name for number in signal.Signals}


class Process(subprocess.Popen):
    """
    A command in a session of its own, and so in a process group whose id is its process id. terminate()
    is for its main process only: a pool child that gets SIGTERM ends at once, in the middle of its job.
    """

    def __init__(self, command: list[str]):
        super().__init__(command, start_new_session=True)

    def kill_group(self) -> None:
        """SIGKILL to all of it: a worker's pool children must not outlive it."""
        with contextlib.suppress(ProcessLookupError, PermissionError):  # nobody is left (see group_runs)
            os.killpg(self.pid, signal.SIGKILL)

    def group_runs(self) -> bool:
        """
        Whether anything of the group still runs. Zombies do not count: the children of a killed worker
        fall to the container's first process, start.sh's shell, which may not have collected them yet.
        """
        try:
            os.killpg(self.pid, 0)
        except (ProcessLookupError, PermissionError):  # none; on macOS, only zombies
            return False
        if not (PROC / "self" / "stat").exists():  # macOS
            return True
        return any(state not in "ZX" for state in self._states())

    def _states(self):
        """Linux: the state of each process of the group. Its killpg() succeeds for zombies, too."""
        for stat in PROC.glob("[0-9]*/stat"):  # "<pid> (<name>) <state> <parent> <group> ..."
            with contextlib.suppress(OSError, ValueError):  # it has ended meanwhile
                state, _, group = stat.read_text(errors="replace").rpartition(")")[2].split()[:3]
                if int(group) == self.pid:
                    yield state


@dataclass
class Service:
    """The worker or beat."""

    name: str
    command: list[str]
    process: Process | None = None
    ended: bool = False  # its main process has: children of it may still run
    started_at: float = 0
    start_at: float = -math.inf  # not before
    wait: float = 0  # the last one before a start
    kill_at: float | None = None  # it was stuck and told to end
    still_since: float = 0  # its mark has not changed since, as far as the supervisor has seen
    stuck_minutes: int = 0  # it was stuck for so long, and its successor has not started yet


def report_restart(name: str, minutes: int) -> threading.Thread:
    """Tells the owner, in a thread: a slow Slack or mail server must not hold the supervisor up."""
    thread = threading.Thread(target=_send_report, args=(name, minutes), daemon=True)
    thread.start()
    return thread


def _send_report(name: str, minutes: int) -> None:
    try:
        from core.alerting import AlertSeverity, send_alert  # only when needed: it brings an HTTP client

        idle = f"{'taken' if name == 'worker' else 'sent'} no job for {minutes} minutes"
        text = f"The Celery {name} ({settings.ENVIRONMENT}) had {idle} and was started again."
        asyncio.run(send_alert(title=f"Celery {name} restarted", message=text, severity=AlertSeverity.ERROR))
    except Exception as error:
        logger.error("The message about a restart could not be sent (%s)", type(error).__name__)


class Supervisor:
    def __init__(
        self,
        start: Callable[[list[str]], Process] = Process,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        read_marks: Callable[[], heartbeat.Marks | None] = heartbeat.read_marks,
        report: Callable[[str, int], object] = report_restart,
    ):
        self._start_process, self._clock, self._sleep = start, clock, sleep
        self._read_marks, self._report = read_marks, report
        self.worker, self.beat = (Service(name, COMMANDS[name]) for name in ("worker", "beat"))
        self.limit = max(900, 3 * settings.CELERY_TASK_TIME_LIMIT)
        self.ending = False
        self._marks: heartbeat.Marks | None = None  # as seen at the last look
        self._looked_at = self._look_at = -math.inf  # the last look, and the next one
        self._beat_changes = 0  # of beat's mark, since the worker's last changed
        self._reported_at = -math.inf

    def end(self, *_) -> None:
        """SIGTERM or SIGINT: run() ends within about a second, and both with it."""
        self.ending = True

    def run(self) -> None:
        while not self.ending:
            self.round()
            self._sleep(ROUND_EVERY)
        self._end_both()

    def round(self) -> None:
        for step, *args in ((self._look_after, self.worker), (self._look_after, self.beat), (self._look_at_the_marks,)):
            try:
                step(*args)
            except Exception as error:
                logger.error("The Celery supervisor goes on after an error (%s)", type(error).__name__)

    def _look_after(self, service: Service) -> None:
        now = self._clock()
        if service.process is None:
            if now >= service.start_at:
                self._start(service, now)
        elif self._has_ended(service, now):
            service.process = None
            self._wait(service, now)
        elif service.kill_at is not None and now >= service.kill_at:
            service.process.kill_group()

    def _start(self, service: Service, now: float) -> None:
        service.started_at = service.still_since = now
        service.ended, service.kill_at = False, None
        if service is self.worker:
            self._beat_changes = 0
        try:
            service.process = self._start_process(service.command)
        except Exception as error:  # no memory or no process id left, no such command
            logger.error("Celery %s could not be started (%s)", service.name, type(error).__name__)
            self._wait(service, now)
            return
        logger.info("Celery %s started (pid %s)", service.name, service.process.pid)
        minutes, service.stuck_minutes = service.stuck_minutes, 0
        if minutes and now - self._reported_at >= REPORT_EVERY:
            self._reported_at = now
            self._report(service.name, minutes)

    def _wait(self, service: Service, now: float) -> None:
        keeps_ending = service.wait and now - service.started_at < SHORT_RUN
        service.wait = min(2 * service.wait, LONGEST_WAIT) if keeps_ending else FIRST_WAIT
        service.start_at = now + service.wait

    def _has_ended(self, service: Service, now: float) -> bool:
        """Whether nothing of the service runs any more. What its main process leaves behind is killed."""
        code = service.process.poll()
        if code is None:
            return False
        if not service.ended:
            service.ended = True
            how = f"exit code {code}" if code >= 0 else f"signal {SIGNALS.get(-code, -code)}"
            logger.warning("Celery %s ended (%s) after %.0f s", service.name, how, now - service.started_at)
        if service.process.group_runs():
            service.process.kill_group()
            return False
        return True

    def _look_at_the_marks(self) -> None:
        if self._clock() < self._look_at:
            return
        self._look_at = self._clock() + LOOK_EVERY
        before, marks = self._marks, self._read_marks()
        now, looked_at = self._clock(), self._looked_at
        self._marks, self._looked_at = marks, now
        if marks is None:
            return
        if before is None or now - looked_at > 3 * LOOK_EVERY:  # what they did meanwhile was not seen
            self.worker.still_since = self.beat.still_since = now
            self._beat_changes = 0
            return
        if marks.beat != before.beat:
            self.beat.still_since = now
            self._beat_changes += 1
        if marks.worker != before.worker:
            self.worker.still_since = now
            self._beat_changes = 0
        if self._is_still(self.beat, now):
            self._replace(self.beat, "sent", now)
        if self._is_still(self.worker, now) and self._beat_changes >= 2:
            self._replace(self.worker, "taken", now)

    def _is_still(self, service: Service, now: float) -> bool:
        """Its process runs, is not being replaced already, and its mark has not changed for the whole limit."""
        lives = service.process is not None and not service.ended and service.kill_at is None
        return lives and now - service.still_since >= self.limit

    def _replace(self, service: Service, did: str, now: float) -> None:
        service.stuck_minutes = int((now - service.still_since) // 60)
        logger.error(
            "Celery %s is stuck: it has %s no job for %d minutes. It is stopped and started again",
            service.name,
            did,
            service.stuck_minutes,
        )
        service.process.terminate()
        service.kill_at = now + KILL_AFTER

    def _end_both(self) -> None:
        logger.info("The Celery supervisor ends, and the worker and beat with it")
        until = self._clock() + END_WITHIN
        running = [service for service in (self.worker, self.beat) if service.process is not None]
        for service in running:
            # Only SIGQUIT makes the worker put the jobs back that do not end in time: after SIGTERM it waits
            # for them, however long they take.
            service.process.send_signal(signal.SIGQUIT if service is self.worker else signal.SIGTERM)
        while running := [service for service in running if not self._has_ended(service, self._clock())]:
            if self._clock() >= until:
                for service in running:
                    service.process.kill_group()
                return
            self._sleep(ROUND_EVERY)


def main() -> None:
    configure_logging()
    supervisor = Supervisor()
    # The shell starts it with SIGQUIT ignored, and a worker that is still starting would inherit that
    signal.signal(signal.SIGQUIT, signal.SIG_DFL)
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, supervisor.end)
    supervisor.run()


if __name__ == "__main__":
    main()
