"""
What a test of the hourly run (workers/tasks/pricing_tasks.py) needs around the task module: a Redis,
Celery's queue and a worker, in the test's own process (2026-12-29).

run_hourly(pricing_tasks) does the hourly run with the jobs it queues, one per merchant.
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Iterator
from typing import NamedTuple
from unittest.mock import patch

from kombu.exceptions import OperationalError
from sqlalchemy import event
from sqlalchemy.orm import Session

# What the text of an exception can carry.
SECRET = "redis://default:s3cret@redis.internal:6379/0"


class RedisHere:
    """
    The commands of Redis that the marks of the runs need, for the real client, on this machine. What
    is stored ends by `passed`, the seconds a test lets pass.
    """

    def __init__(self):
        self.passed = 0
        self.stored: dict[str, tuple[str, int]] = {}
        self.url = ""

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator["RedisHere"]:
        server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.url = f"redis://127.0.0.1:{server.sockets[0].getsockname()[1]}/0"
        try:
            yield self
        finally:
            server.close()

    def marks(self) -> dict[str, tuple[str, int]]:
        """What is stored now: the last two parts of the key -> its value, and how long it still lasts."""
        return {
            key.split(":", 2)[2]: (value, ends - self.passed)
            for key, (value, ends) in self.stored.items()
            if ends > self.passed
        }

    async def _serve(self, reader, writer):
        watched, queued = {}, None
        with contextlib.suppress(ConnectionError, asyncio.IncompleteReadError):
            while head := await reader.readline():  # "*<words>", then "$<length>" and the word for each
                words = []
                for _ in range(int(head[1:])):
                    length = int((await reader.readline())[1:])
                    words.append((await reader.readexactly(length + 2))[:-2].decode())
                if words[0] == "WATCH":
                    watched, answer = {key: self.stored.get(key) for key in words[1:]}, "+OK\r\n"
                elif words[0] == "MULTI":
                    queued, answer = [], "+OK\r\n"
                elif words[0] == "EXEC":
                    unchanged = all(self.stored.get(key) == before for key, before in watched.items())
                    answers = [self._answer(*command) for command in queued] if unchanged else None
                    answer = "*-1\r\n" if answers is None else f"*{len(answers)}\r\n" + "".join(answers)
                    watched, queued = {}, None
                elif queued is not None:
                    queued.append(words)
                    answer = "+QUEUED\r\n"
                else:
                    answer = self._answer(*words)
                writer.write(answer.encode())
                await writer.drain()
        writer.close()

    def _answer(self, command, key="", *rest) -> str:
        value, ends = self.stored.get(key, ("", 0))
        there = ends > self.passed
        if command == "SET":
            if "NX" in rest and there:
                return "$-1\r\n"
            self.stored[key] = (rest[0], self.passed + int(rest[rest.index("EX") + 1]))
            return "+OK\r\n"
        if command == "GET":
            return f"${len(value)}\r\n{value}\r\n" if there else "$-1\r\n"
        if command == "EXPIRE" and there:
            self.stored[key] = (value, self.passed + int(rest[0]))
        if command == "DEL":
            self.stored.pop(key, None)
        if command in ("EXPIRE", "DEL", "EXISTS"):
            return f":{int(there)}\r\n"
        assert command in ("CLIENT", "UNWATCH"), command
        return "+OK\r\n"


class Job(NamedTuple):
    id: str
    args: list
    kwargs: dict
    options: dict


class Worker:
    """
    Celery's queue for generate_recommendations_for_merchant, and a worker that takes its jobs one
    after the other: those with the lowest priority number first, as Redis hands them out. It leaves
    `expires` and `countdown` to the test.
    """

    def __init__(self, pricing_tasks, redis: RedisHere):
        self.redis = redis
        self.waiting: list[Job] = []
        self.takes_jobs = True  # else the queue cannot be reached
        self._task = pricing_tasks.generate_recommendations_for_merchant
        self._count = 0

    def put(self, args=(), kwargs=None, **options) -> None:
        if not self.takes_jobs:
            raise OperationalError(f"Error 111 connecting to {SECRET}. Connection refused.")
        self._count += 1
        self.waiting.append(Job(f"job-{self._count}", *json.loads(json.dumps([args, kwargs or {}])), options))

    async def do(self, job: Job) -> dict:
        self._task.push_request(id=job.id)
        try:
            running = self._task.run(*job.args, **job.kwargs)
        finally:
            self._task.pop_request()
        return await running

    async def do_next(self) -> dict:
        job = min(self.waiting, key=lambda waiting: waiting.options.get("priority") or 0)
        self.waiting.remove(job)
        return await self.do(job)

    async def do_all(self) -> list[dict]:
        """The results of every job that waits, and of those they queue."""
        results = []
        while self.waiting:
            assert len(results) < 60, "the run does not end"
            results.append(await self.do_next())
        return results


@contextlib.asynccontextmanager
async def a_worker(pricing_tasks) -> AsyncIterator[Worker]:
    """A Redis and a worker for the merchants' jobs of this copy of pricing_tasks."""
    runs = pricing_tasks.generation_runs
    async with RedisHere().running() as redis:
        worker = Worker(pricing_tasks, redis)
        with (
            patch.object(runs.settings, "REDIS_URL", redis.url),
            patch.object(runs, "AT_WORK_SECONDS", 330),  # these two are worked out from the settings, which
            patch.object(pricing_tasks, "MERCHANT_RUN_SECONDS", 60),  # tests/conftest.py replaces with a mock
            patch.object(pricing_tasks.generate_recommendations_for_merchant, "apply_async", worker.put),
            patch.object(pricing_tasks, "run_async", lambda coroutine: coroutine),
        ):
            yield worker


@contextlib.contextmanager
def open_transactions() -> Iterator[set]:
    """The database transactions that are open at any moment meanwhile. Each keeps a connection."""
    begun = set()

    def begins(session, transaction, connection):
        begun.add(transaction)

    def ends(session, transaction):
        begun.discard(transaction)

    event.listen(Session, "after_begin", begins)
    event.listen(Session, "after_transaction_end", ends)
    try:
        yield begun
    finally:
        event.remove(Session, "after_begin", begins)
        event.remove(Session, "after_transaction_end", ends)


async def run_hourly(pricing_tasks) -> dict:
    """The hourly run with all of its merchants' jobs, and their counts added up."""
    async with a_worker(pricing_tasks) as worker:
        total = await pricing_tasks._generate_all_recommendations()
        for result in await worker.do_all():
            for count, number in result.items():
                total[count] = total.get(count, 0) + number
    return {"products_checked": 0, "recommendations_created": 0, "auto_applied": 0, **total}
