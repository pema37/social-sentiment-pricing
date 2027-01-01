"""
The rate limits, the AI budgets and the price check when Redis fails (BUG-713, 2026-12-23).

The limiter pings Redis once, at the start, and counts in memory when it gets no answer. A Redis
that failed later raised inside every route with a limit (81 of them, sign-in included): 500
until it was back. One that took connections and never answered held the whole API process,
because the limiter's Redis client waits on the event loop and had no read timeout. Now a count
that Redis does not make is made in memory, per worker, and Redis is left alone for a while
(core.rate_limit.RedisOrMemoryStorage; the price check has a client of its own and does the same).

Redis is a stand-in on a port of this machine (StandInRedis), reached through the real limiter,
the real limits storage and the real redis client. Nothing else is sent over the network.
"""

import contextlib
import hashlib
import importlib
import importlib.util
import socket
import socketserver
import threading
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException, Request
from limits.storage import MemoryStorage, RedisStorage
from slowapi.errors import RateLimitExceeded

# The first test, and the first of the price check, pay for importing the application modules.
pytestmark = pytest.mark.timeout(120)

PRICE_CHECK = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "price_check.py"
# How long the clients wait for the stand-in, instead of REDIS_TIMEOUT_SECONDS: on a busy machine
# its answers took up to 0.7 seconds.
PATIENCE_SECONDS = 1.0
RATE_LIMITED = {"detail": "Too many requests. Please try again later."}


# ---------------------------------------------------------------------------
# A Redis that can fail
# ---------------------------------------------------------------------------

# The script with which limits reads a moving window (an AI budget's). The others used here count.
READS_A_WINDOW = hashlib.sha1(RedisStorage.SCRIPT_MOVING_WINDOW).hexdigest()


class _Connection(socketserver.StreamRequestHandler):
    def _command(self) -> list[str]:
        """The words of the next command. ValueError at the end of the stream."""
        words = []
        for _ in range(int(self.rfile.readline()[1:])):
            size = int(self.rfile.readline()[1:])
            words.append(self.rfile.read(size + 2)[:-2].decode())
        return words

    def handle(self):
        stand_in = self.server.stand_in
        stand_in.connections += 1
        stand_in.open.append(self.request)
        with contextlib.suppress(OSError, ValueError):  # closed, by the client or by the stand-in
            while True:
                words = self._command()
                if words != ["MULTI"]:
                    self.wfile.write(stand_in.answer(words))
                    continue
                answers = [stand_in.answer(command) for command in iter(self._command, ["EXEC"])]
                if all(answers):
                    queued = b"+QUEUED\r\n" * len(answers)
                    self.wfile.write(b"+OK\r\n%b*%d\r\n%b" % (queued, len(answers), b"".join(answers)))


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class StandInRedis:
    """
    The commands that the limits, the AI budgets and the price check send, on a port of this
    machine. It counts and refuses nothing: the limits' scripts that refuse are not run here.

    fails(how), until answers_again():
      lost            connections are closed and refused
      hangs           connections are taken, nothing is answered
      holds_writes    a PING and a GET are answered, a count is not (its writes are paused, for a failover)
      refuses_writes  a PING and a GET are answered, a count is an error (its memory is full)
      answers_nobody  a count is made and not answered (the answer is lost, or too late)
    """

    def __init__(self):
        self.counts: Counter[str] = Counter()
        self.expiries: dict[str, int] = {}
        self.connections = 0
        self.open: list[socket.socket] = []
        self.failure = ""
        self._port = 0
        self._start()

    @property
    def url(self) -> str:
        # Not "localhost" or 127.0.0.1: the limiter takes those for a development machine and
        # counts in memory from the start. This is another name of the same address.
        return f"redis://127.1:{self._port}/0"

    def answer(self, words: list[str]) -> bytes:
        """What goes back for one command: b"" for nothing."""
        command = words[0]
        if self.failure == "hangs":
            return b""
        if command == "PING":
            return b"+PONG\r\n"
        if command == "CLIENT":  # CLIENT SETINFO, sent with every new connection
            return b"+OK\r\n"
        if command == "GET":  # what an answer of an AI provider added to the day's total
            count = str(self.counts[words[1]]) if words[1] in self.counts else None
            return b"$%d\r\n%b\r\n" % (len(count), count.encode()) if count else b"$-1\r\n"
        if self.failure == "holds_writes":
            return b""
        if command == "EVALSHA" and words[1] == READS_A_WINDOW:
            return b"$-1\r\n"  # nothing in it
        if self.failure == "refuses_writes":
            return b"-OOM command not allowed when used memory > 'maxmemory'.\r\n"
        answer = self._write(command, words[1:])
        return b"" if self.failure == "answers_nobody" else answer

    def _write(self, command: str, arguments: list[str]) -> bytes:
        if command == "EVALSHA":  # a script that counts: sha, 1, key, ..., seconds, amount
            key, seconds, amount = arguments[2], int(arguments[-2]), int(arguments[-1])
            self.counts[key] += amount
            self.expiries.setdefault(key, seconds)
            return b":%d\r\n" % self.counts[key]
        key = arguments[0]
        if command == "SET":  # key, value, NX, EX, seconds
            if "NX" in arguments and key in self.counts:
                return b"$-1\r\n"
            self.counts[key], self.expiries[key] = int(arguments[1]), int(arguments[arguments.index("EX") + 1])
            return b"+OK\r\n"
        if command == "INCRBY":
            self.counts[key] += int(arguments[1])
            return b":%d\r\n" % self.counts[key]
        if command == "EXPIRE":
            self.expiries[key] = int(arguments[1])
            return b":1\r\n"
        if command == "LPOP":  # the newest entry of a moving window
            self.counts[key] -= 1
            return b"$1\r\n0\r\n"
        return b"-ERR unknown command '%b'\r\n" % command.encode()

    def fails(self, how: str) -> None:
        self.failure = how
        if how == "lost":
            self.stop()

    def answers_again(self) -> None:
        if self.failure == "lost":
            self._start()
        self.failure = ""

    def _start(self) -> None:
        self._server = _Server(("127.0.0.1", self._port), _Connection)
        self._server.stand_in = self
        self._port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        for connection in self.open:
            with contextlib.suppress(OSError):  # closed already
                connection.shutdown(socket.SHUT_RDWR)
        self.open.clear()


FAILURES = ["lost", "hangs", "holds_writes", "refuses_writes"]


@pytest.fixture
def redis():
    stand_in = StandInRedis()
    yield stand_in
    if stand_in.failure != "lost":
        stand_in.stop()


@pytest.fixture
def rate_limit(real_application_modules):
    return importlib.import_module("core.rate_limit")


@pytest.fixture
def limiter(rate_limit, redis, settings, monkeypatch):
    """What core.rate_limit builds at the start on a Redis that answers then, in its place."""
    monkeypatch.setattr(settings, "REDIS_URL", redis.url)
    monkeypatch.setattr(rate_limit, "REDIS_TIMEOUT_SECONDS", PATIENCE_SECONDS)
    limiter = rate_limit._create_limiter()
    monkeypatch.setattr(rate_limit, "limiter", limiter)
    return limiter


@pytest.fixture
def logger(rate_limit, monkeypatch):
    logger = MagicMock()
    monkeypatch.setattr(rate_limit, "logger", logger)
    return logger


def waits_of(client) -> tuple[float, float, int]:
    """How long a redis client waits for a connection and for an answer, and how often it asks again."""
    connection = client.connection_pool.make_connection()  # not opened
    return connection.socket_connect_timeout, connection.socket_timeout, connection.retry.get_retries()


def seconds_later(module, seconds: float, monkeypatch) -> None:
    """Move the clock on which `module` leaves a failed Redis alone."""
    moment = time.monotonic() + seconds
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: moment, time=time.time))


# ---------------------------------------------------------------------------
# The limits of the routes
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def sign_in(rate_limit, limiter):
    """`await sign_in(n)`: the status codes of n requests to a route with sign-in's limit, five a minute.
    With `visitor`, as they come from that address through Railway."""
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)

    @app.post("/login")
    @limiter.limit(rate_limit.AUTH_RATE_LIMIT)
    async def login(request: Request):
        return {"ok": True}

    # With raise_app_exceptions=False an error is a 500, as the server answers it.
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.actualprice.test") as client:

        async def send(times: int, visitor: str | None = None) -> list[int]:
            headers = {"X-Real-IP": visitor} if visitor else {}
            answers = [await client.post("/login", headers=headers) for _ in range(times)]
            assert all(answer.json() == RATE_LIMITED for answer in answers if answer.status_code == 429)
            return [answer.status_code for answer in answers]

        yield send


class TestARouteWithALimit:
    async def test_it_counts_in_redis_while_that_answers(self, sign_in, limiter, redis):
        assert await sign_in(6) == [200] * 5 + [429]
        assert list(redis.counts.values()) == [6]
        assert waits_of(limiter.limiter.storage._redis.storage) == (PATIENCE_SECONDS, PATIENCE_SECONDS, 0)

    async def test_its_keys_in_redis_name_the_visitor(self, sign_in, redis):
        """What docs/pre-deploy-checklist.md looks for after a deploy (BUG-1109)."""
        await sign_in(1, visitor="203.0.113.7")
        await sign_in(1, visitor="2001:db8:1:2::7")

        keys = [key.partition("//login/")[0] for key in redis.counts]
        assert keys == ["LIMITS:LIMITER/203.0.113.7", "LIMITS:LIMITER/2001:db8:1:2::/64"]

    @pytest.mark.parametrize("failure", FAILURES)
    async def test_it_keeps_its_limit_in_memory_when_redis_fails(self, sign_in, redis, logger, failure):
        assert await sign_in(2) == [200, 200]
        redis.fails(failure)

        assert await sign_in(6) == [200] * 5 + [429], "counted anew, in memory"
        assert list(redis.counts.values()) == [2]

        # One question for all six requests: each one to a Redis that hangs holds the whole API.
        logger.warning.assert_called_once()
        logged = repr(logger.warning.call_args)
        assert "Error'" in logged, "the type is there: ConnectionError, TimeoutError, OutOfMemoryError"
        assert "127.1" not in logged and "OOM" not in logged

    @pytest.mark.parametrize("failure", FAILURES)
    async def test_it_goes_back_to_redis_after_the_pause(self, sign_in, rate_limit, redis, failure, monkeypatch):
        redis.fails(failure)
        assert await sign_in(1) == [200]
        redis.answers_again()

        seconds_later(rate_limit, rate_limit.REDIS_RETRY_SECONDS / 2, monkeypatch)
        assert await sign_in(1) == [200]
        assert not redis.counts, "asked before the pause was over"

        before = redis.connections
        seconds_later(rate_limit, rate_limit.REDIS_RETRY_SECONDS, monkeypatch)
        assert await sign_in(3) == [200] * 3
        assert list(redis.counts.values()) == [3]
        assert redis.connections == before + 1, "a new connection: the host can be another server now"

    @pytest.mark.parametrize("failure", FAILURES)
    async def test_an_outage_longer_than_the_pause(self, sign_in, rate_limit, redis, logger, failure, monkeypatch):
        redis.fails(failure)
        assert await sign_in(3) == [200] * 3

        seconds_later(rate_limit, rate_limit.REDIS_RETRY_SECONDS, monkeypatch)
        assert await sign_in(3) == [200, 200, 429], "the count in memory goes on"
        assert logger.warning.call_count == 2, "asked once more, then left alone again"


# ---------------------------------------------------------------------------
# The start
# ---------------------------------------------------------------------------


class TestTheStart:
    def test_a_redis_that_hangs_does_not_hold_it(self, rate_limit, redis, settings, monkeypatch):
        monkeypatch.setattr(settings, "REDIS_URL", redis.url)
        redis.fails("hangs")
        started = time.monotonic()

        limiter = rate_limit._create_limiter()

        assert time.monotonic() - started < 10, "it waits two seconds; the rest is for a busy machine"
        assert type(limiter.limiter.storage).__name__ == "MemoryStorage"
        assert redis.connections >= 1, "it was not asked: the test proves nothing"

    @pytest.mark.parametrize(
        "url",
        [
            pytest.param("redis://default:s3cret-7f3a@cache-7f3a.invalid:6379/0", id="a-host-that-is-not-there"),
            # A "/" in a password ends the host part: the port is then "s3cret-7f3a", and the error quotes it.
            pytest.param("redis://default:s3cret-7f3a/x@cache:6379/0", id="a-url-that-cannot-be-read"),
        ],
    )
    def test_the_warning_names_the_errors_type_not_its_text(self, rate_limit, logger, settings, monkeypatch, url):
        def no_such_host(*args, **kwargs):
            raise socket.gaierror(8, "nodename nor servname provided, or not known")

        monkeypatch.setattr(socket, "getaddrinfo", no_such_host)
        monkeypatch.setattr(settings, "REDIS_URL", url)

        rate_limit._create_limiter()

        logged = repr(logger.mock_calls)
        assert "Redis connection failed for rate limiter" in logged
        assert "Error'" in logged, "the type is there: ConnectionError, ValueError"
        assert "7f3a" not in logged


# ---------------------------------------------------------------------------
# What else is counted in the limiter's storage
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("limiter")
class TestAnAIBudget:
    @pytest.fixture(autouse=True)
    def _two_a_minute(self, rate_limit, monkeypatch):
        monkeypatch.setattr(rate_limit, "AI_CALL_RATE_LIMIT", "2/minute;3/hour")
        monkeypatch.setattr(rate_limit, "AI_PIPELINE_RATE_LIMIT", "2/minute;3/hour")

    def _refused(self, charge, user) -> None:
        with pytest.raises(HTTPException) as caught:
            charge(user)
        assert caught.value.status_code == 429
        assert 1 <= int(caught.value.headers["Retry-After"]) <= 60

    def test_it_is_counted_in_redis_while_that_answers(self, rate_limit, redis):
        user = uuid4()

        rate_limit.charge_ai_call(user)

        assert sorted(redis.expiries.values()) == [60, 3600]
        assert list(redis.counts.values()) == [1, 1]
        assert all(str(user) in key for key in redis.counts)

    def test_a_budget_spent_in_redis_is_refused(self, rate_limit, limiter, monkeypatch):
        """Redis's no is an answer, not a failure: the memory is not asked for a second budget."""
        monkeypatch.setattr(limiter.limiter.storage, "_redis", MemoryStorage())  # the stand-in refuses nothing
        user = uuid4()

        rate_limit.charge_ai_call(user)
        rate_limit.charge_ai_call(user)

        self._refused(rate_limit.charge_ai_call, user)
        self._refused(rate_limit.check_ai_call_budget, user)

    @pytest.mark.parametrize("failure", FAILURES)
    def test_it_is_counted_in_memory_from_the_first_charge(self, rate_limit, redis, logger, failure):
        redis.fails(failure)
        user, other = uuid4(), uuid4()

        for charge in (rate_limit.charge_ai_call, rate_limit.charge_ai_pipeline):
            charge(user)
            charge(user)
            self._refused(charge, user)
        assert rate_limit.grant_ai_calls(other, 5) == 2, "the budget of one user, not of all"
        logger.warning.assert_called_once()

    @pytest.mark.parametrize("failure", FAILURES)
    def test_the_check_that_counts_nothing_goes_over_too(self, rate_limit, redis, failure):
        redis.fails(failure)
        user = uuid4()

        rate_limit.check_ai_call_budget(user)  # the first to ask Redis: not refused
        assert rate_limit.grant_ai_calls(user, 2) == 2
        self._refused(rate_limit.check_ai_call_budget, user)


@pytest.mark.usefixtures("limiter")
class TestTheDaysTotalForAI:
    """BUG-709: core/ai_spend.py counts in the same storage."""

    @pytest.fixture
    def spend(self, real_application_modules, monkeypatch):
        module = importlib.import_module("core.ai_spend")
        module._account.set(None)  # a test before this one may have charged someone
        monkeypatch.setattr(module, "DOLLARS_PER_DAY", 8)
        return module

    def test_it_is_counted_in_redis_while_that_answers(self, spend, redis):
        """For all processes together: the API's and the worker's."""
        spend.count_ai_spend(3_000_000)
        spend.count_ai_spend(4_999_999)
        assert spend.ai_spend_left()

        spend.count_ai_spend(1)

        assert not spend.ai_spend_left()
        assert list(redis.counts.values()) == [8_000_000]
        assert list(redis.expiries.values()) == [24 * 60 * 60]

    @pytest.mark.parametrize("failure", FAILURES)
    def test_it_is_counted_in_memory_when_redis_fails(self, spend, redis, failure):
        redis.fails(failure)
        assert spend.ai_spend_left()

        spend.count_ai_spend(8_000_000)

        assert not spend.ai_spend_left()


@pytest.mark.usefixtures("limiter")
@pytest.mark.parametrize("failure", FAILURES)
def test_the_quota_of_reset_mails_is_kept_in_memory(rate_limit, redis, failure):
    redis.fails(failure)

    assert [rate_limit.reset_mail_quota_ok("merchant@example.com") for _ in range(4)] == [True] * 3 + [False]


@pytest.mark.usefixtures("limiter")
@pytest.mark.parametrize("failure", ["", *FAILURES])
def test_a_confirmation_mail_that_never_left_is_taken_back(rate_limit, redis, failure):
    """Where it was counted: in Redis, or in memory while that fails (BUG-840)."""
    redis.fails(failure)
    account_id, address = uuid4(), "merchant@example.com"

    for _ in range(4):  # one more than an hour allows
        assert rate_limit.confirmation_mail_quota_ok(account_id, address, "203.0.113.7")
        rate_limit.take_back_confirmation_mail(account_id, address)

    assert sorted(redis.counts.values()) == ([] if failure else [0, 0, 0, 0, 0, 4])  # the last: the visitor's


# ---------------------------------------------------------------------------
# The public price check: ten an hour per client, counted with a Redis client of its own
# ---------------------------------------------------------------------------


class TestThePriceCheck:
    @pytest.fixture
    def price_check(self, real_application_modules, settings, redis, monkeypatch):
        """The route's module, a new one for each test, from its file: its package imports every router."""
        spec = importlib.util.spec_from_file_location("price_check_without_redis", PRICE_CHECK)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        monkeypatch.setattr(settings, "REDIS_URL", redis.url)
        module.REDIS_TIMEOUT_SECONDS = PATIENCE_SECONDS
        module.logger = MagicMock()
        return module

    def test_it_counts_in_redis_while_that_answers(self, price_check, redis):
        assert [price_check._check_rate_limit("a client") for _ in range(11)] == [True] * 10 + [False]

        assert list(redis.counts.values()) == [11]
        assert list(redis.expiries.values()) == [3600]
        assert waits_of(price_check._redis_client) == (PATIENCE_SECONDS, PATIENCE_SECONDS, 0)

    @pytest.mark.parametrize("failure", FAILURES)
    def test_a_redis_that_fails_at_first_is_asked_once(self, price_check, redis, failure):
        redis.fails(failure)

        assert [price_check._check_rate_limit("a client") for _ in range(11)] == [True] * 10 + [False]

        price_check.logger.warning.assert_called_once()
        assert not redis.counts

    @pytest.mark.parametrize("failure", FAILURES)
    def test_a_redis_that_fails_later_is_asked_once(self, price_check, redis, failure):
        assert price_check._check_rate_limit("a client") is True
        redis.fails(failure)

        assert [price_check._check_rate_limit("a client") for _ in range(11)] == [True] * 10 + [False]

        price_check.logger.warning.assert_called_once()
        assert list(redis.counts.values()) == [1]

    def test_it_goes_back_to_redis_after_the_pause(self, price_check, redis, monkeypatch):
        redis.fails("hangs")
        price_check._check_rate_limit("a client")
        redis.answers_again()

        seconds_later(price_check, price_check.REDIS_RETRY_SECONDS / 2, monkeypatch)
        price_check._check_rate_limit("a client")
        assert not redis.counts, "asked before the pause was over"

        seconds_later(price_check, price_check.REDIS_RETRY_SECONDS, monkeypatch)
        assert price_check._check_rate_limit("a client") is True
        assert list(redis.counts.values()) == [1]

    def test_an_outage_longer_than_the_pause(self, price_check, redis, monkeypatch):
        redis.fails("hangs")
        assert [price_check._check_rate_limit("a client") for _ in range(6)] == [True] * 6

        seconds_later(price_check, price_check.REDIS_RETRY_SECONDS, monkeypatch)
        assert [price_check._check_rate_limit("a client") for _ in range(5)] == [True] * 4 + [False]
        assert price_check.logger.warning.call_count == 2, "asked once more, then left alone again"

    def test_a_client_that_failed_is_closed(self, price_check, redis, monkeypatch):
        """Dropped only, after a refusal, it kept its connection until the garbage collector ran."""
        price_check._check_rate_limit("a client")
        close = MagicMock(wraps=price_check._redis_client.close)
        monkeypatch.setattr(price_check._redis_client, "close", close)
        redis.fails("refuses_writes")

        price_check._check_rate_limit("a client")

        close.assert_called_once()
        assert price_check._redis_client is None

    def test_a_count_that_is_made_but_not_answered_expires(self, price_check, redis):
        """Without an expiry it would stay for good, and refuse the client once it has reached ten."""
        price_check._check_rate_limit("another client")  # connected
        redis.fails("answers_nobody")

        assert price_check._check_rate_limit("a client") is True

        assert redis.counts["price_check_rl:a client"] == 1
        assert redis.expiries["price_check_rl:a client"] == 3600


def test_the_documented_times(rate_limit):
    """How long Redis is waited for, and left alone. The tests above need no particular figure."""
    assert (rate_limit.REDIS_TIMEOUT_SECONDS, rate_limit.REDIS_RETRY_SECONDS) == (0.25, 30.0)
