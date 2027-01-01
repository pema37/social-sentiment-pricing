"""
What one signed-in user can make the AI providers do is bounded per user (2026-12-15).

Until then the only bounds were slowapi's, on a few routes: counted per client address and per
URL path, so a route with a path parameter (/products/{id}/price-suggestion) kept a counter of
its own for every product, and most AI routes had none. core/rate_limit.py now keeps two
budgets per user id, in the limiter's storage:

  AI_PIPELINE_RATE_LIMIT  multi-agent runs       charge_ai_pipeline, ai_pipeline_allowed
  AI_CALL_RATE_LIMIT      single model calls     charge_ai_call, grant_ai_calls

Checked here on the real module with its in-memory storage: the numbers, that a budget belongs
to one user and one kind of work, the answer of a spent budget (429, the limiter's text, a
Retry-After that fits the window), partial grants, that asking again during a spent minute
does not use up the hour, that nothing is granted when the counters cannot be reached, and
that everything is while the limiter is switched off.

FIX (2026-12-21): the budgets count moving windows (core.rate_limit._budget_counter). As fixed
windows, which start at a user's first unit, they let a user spend an hour's runs at the end of
one window and as many again at the start of the next. TestMovingWindows moves a stand-in clock:
a unit leaves its window a window's length after it was counted, and a refused charge waits for
the oldest unit of the window to leave it.

Also 2026-12-21: check_ai_call_budget answers a spent call budget with the same 429 and counts
nothing, for the trend analyses, which read the account's data before they know whether they
will ask the model (TestCheckingTheCallBudget).

BUG-710 (2026-12-29): a request that took a call can count a second one for the same user, when an
answer of Gemini's was billed and OpenAI is asked after it: core/ai_payer.py (TestASecondPaidCall).
Which requests do that is checked in test_ai_routes_hold_no_connection.py, on every AI route.

Also here, because the same change added them: core/uploads.py (a bounded read of an uploaded
image) and the length bounds of the request schemas whose texts go into prompts.

The routes that count against the budgets are checked in test_ai_spend_routes.py.
"""

import asyncio
import contextvars
import importlib
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

# The first test pays for importing the application modules.
pytestmark = pytest.mark.timeout(300)

# What a storage error may say: its URL, password included. Never in a log line.
STORAGE_SECRET = "redis://default:s3cret-pw@cache.internal:6379/0"


@pytest.fixture
def rate_limit(real_application_modules):
    """core.rate_limit on its in-memory storage, with every counter cleared before and after."""
    module = importlib.import_module("core.rate_limit")
    module.limiter.reset()
    yield module
    module.limiter.reset()


def refused(charge, user) -> HTTPException:
    with pytest.raises(HTTPException) as caught:
        charge(user)
    return caught.value


def retry_after(exc: HTTPException) -> int:
    return int(exc.headers["Retry-After"])


# ---------------------------------------------------------------------------
# The budgets
# ---------------------------------------------------------------------------


def test_the_budgets(rate_limit):
    """Changing a number is a decision: what a user can spend, and what a merchant runs into."""
    assert rate_limit.AI_PIPELINE_RATE_LIMIT == "5/minute;40/hour"
    assert rate_limit.AI_CALL_RATE_LIMIT == "30/minute;300/hour"


class TestPipelineBudget:
    def test_five_runs_a_minute_then_429(self, rate_limit):
        user = uuid4()
        for _ in range(5):
            rate_limit.charge_ai_pipeline(user)

        exc = refused(rate_limit.charge_ai_pipeline, user)

        assert exc.status_code == 429
        assert exc.detail == "Too many requests. Please try again later."
        assert exc.detail == rate_limit.RATE_LIMITED_MESSAGE
        assert 1 <= retry_after(exc) <= 60

    def test_a_budget_belongs_to_one_user(self, rate_limit):
        spender, other = uuid4(), uuid4()
        for _ in range(5):
            rate_limit.charge_ai_pipeline(spender)
        refused(rate_limit.charge_ai_pipeline, spender)

        rate_limit.charge_ai_pipeline(other)  # not refused

    def test_the_user_id_as_text_is_the_same_user(self, rate_limit):
        """The WebSocket handshake gives the id as text, the HTTP routes as a UUID."""
        user = uuid4()
        for _ in range(3):
            rate_limit.charge_ai_pipeline(user)
        for _ in range(2):
            assert rate_limit.ai_pipeline_allowed(str(user)) is True

        assert rate_limit.ai_pipeline_allowed(str(user)) is False
        refused(rate_limit.charge_ai_pipeline, user)

    def test_runs_and_single_calls_are_counted_apart(self, rate_limit):
        user = uuid4()
        for _ in range(5):
            rate_limit.charge_ai_pipeline(user)
        refused(rate_limit.charge_ai_pipeline, user)

        rate_limit.charge_ai_call(user)  # not refused
        assert rate_limit.grant_ai_calls(user, 100) == 29

    def test_runs_and_single_calls_are_apart_with_the_same_numbers_too(self, rate_limit, monkeypatch):
        """A counter's name holds its limit's numbers. Without them, the budget's own name keeps it apart."""
        monkeypatch.setattr(rate_limit, "AI_PIPELINE_RATE_LIMIT", "2/minute")
        monkeypatch.setattr(rate_limit, "AI_CALL_RATE_LIMIT", "2/minute")
        user = uuid4()
        for _ in range(2):
            rate_limit.charge_ai_pipeline(user)
        refused(rate_limit.charge_ai_pipeline, user)

        assert rate_limit.grant_ai_calls(user, 5) == 2

    def test_the_hour_is_bounded_too(self, rate_limit, monkeypatch):
        monkeypatch.setattr(rate_limit, "AI_PIPELINE_RATE_LIMIT", "10/minute;3/hour")
        user = uuid4()
        for _ in range(3):
            rate_limit.charge_ai_pipeline(user)

        exc = refused(rate_limit.charge_ai_pipeline, user)

        assert exc.status_code == 429
        # The minute has room; the wait is the hour's.
        assert 60 < retry_after(exc) <= 3600

    @pytest.mark.parametrize("limit", ["2/minute;10/hour", "10/hour;2/minute"], ids=["minute-first", "hour-first"])
    def test_asking_again_during_a_spent_minute_does_not_use_up_the_hour(self, rate_limit, monkeypatch, limit):
        from limits import parse

        monkeypatch.setattr(rate_limit, "AI_PIPELINE_RATE_LIMIT", limit)
        user = uuid4()
        for _ in range(2):
            rate_limit.charge_ai_pipeline(user)
        for _ in range(6):
            refused(rate_limit.charge_ai_pipeline, user)

        # Read through the budgets' own counter (moving windows), not slowapi's fixed-window strategy.
        hour = rate_limit._budget_counter().get_window_stats(parse("10/hour"), f"user:{user}", "ai-pipeline")

        assert hour.remaining == 8

    def test_allowed_is_the_same_budget_without_the_exception(self, rate_limit):
        user = uuid4()

        assert [rate_limit.ai_pipeline_allowed(user) for _ in range(7)] == [True] * 5 + [False] * 2
        refused(rate_limit.charge_ai_pipeline, user)


class TestCallBudget:
    def test_thirty_calls_a_minute_then_429(self, rate_limit):
        user = uuid4()
        for _ in range(30):
            rate_limit.charge_ai_call(user)

        exc = refused(rate_limit.charge_ai_call, user)

        assert (exc.status_code, exc.detail) == (429, rate_limit.RATE_LIMITED_MESSAGE)
        assert 1 <= retry_after(exc) <= 60

    def test_grants_one_call_at_a_time_until_the_budget_is_spent(self, rate_limit):
        user = uuid4()

        assert [rate_limit.grant_ai_calls(user) for _ in range(32)] == [1] * 30 + [0, 0]

    def test_grants_what_is_left_of_a_larger_request(self, rate_limit):
        user = uuid4()

        assert rate_limit.grant_ai_calls(user, 25) == 25
        assert rate_limit.grant_ai_calls(user, 10) == 5
        assert rate_limit.grant_ai_calls(user, 3) == 0
        assert rate_limit.grant_ai_calls(user) == 0
        refused(rate_limit.charge_ai_call, user)

    def test_granted_calls_and_charged_calls_are_one_budget(self, rate_limit):
        user = uuid4()
        for _ in range(28):
            rate_limit.charge_ai_call(user)

        assert rate_limit.grant_ai_calls(user, 5) == 2

    @pytest.mark.parametrize("wanted", [0, -3])
    def test_asking_for_nothing_grants_and_counts_nothing(self, rate_limit, wanted):
        user = uuid4()

        assert rate_limit.grant_ai_calls(user, wanted) == 0
        assert rate_limit.grant_ai_calls(user, 100) == 30

    def test_the_hour_bounds_a_larger_request_too(self, rate_limit, monkeypatch):
        monkeypatch.setattr(rate_limit, "AI_CALL_RATE_LIMIT", "30/minute;40/hour")
        user = uuid4()
        assert rate_limit.grant_ai_calls(user, 30) == 30
        rate_limit.limiter.limiter.clear(
            importlib.import_module("limits").parse("30/minute"), f"user:{user}", "ai-call"
        )  # the next minute

        assert rate_limit.grant_ai_calls(user, 30) == 10
        assert rate_limit.grant_ai_calls(user, 1) == 0


class TestCheckingTheCallBudget:
    """check_ai_call_budget: the 429 of a spent call budget, counting nothing."""

    def test_a_check_counts_nothing(self, rate_limit):
        user = uuid4()

        for _ in range(100):
            rate_limit.check_ai_call_budget(user)

        assert rate_limit.grant_ai_calls(user, 10_000) == 30
        assert rate_limit.ai_pipeline_allowed(user) is True  # nor a run

    def test_a_check_passes_while_one_call_is_left_and_refuses_once_none_is(self, rate_limit):
        user = uuid4()
        assert rate_limit.grant_ai_calls(user, 29) == 29

        rate_limit.check_ai_call_budget(user)
        rate_limit.charge_ai_call(user)  # the last one
        exc = refused(rate_limit.check_ai_call_budget, user)

        assert (exc.status_code, exc.detail) == (429, rate_limit.RATE_LIMITED_MESSAGE)
        assert 1 <= retry_after(exc) <= 60

    def test_a_spent_hour_refuses_too(self, rate_limit, monkeypatch):
        monkeypatch.setattr(rate_limit, "AI_CALL_RATE_LIMIT", "30/minute;3/hour")
        user = uuid4()
        assert rate_limit.grant_ai_calls(user, 3) == 3  # the minute has 27 left, the hour none

        exc = refused(rate_limit.check_ai_call_budget, user)

        assert HOUR - 60 < retry_after(exc) <= HOUR

    def test_the_check_reads_the_call_budget_only(self, rate_limit):
        """A spent pipeline budget is no reason to refuse a single call."""
        user = uuid4()
        while rate_limit.ai_pipeline_allowed(user):
            pass

        rate_limit.check_ai_call_budget(user)

    def test_another_users_spent_budget_refuses_nobody_else(self, rate_limit):
        spender, other = uuid4(), uuid4()
        rate_limit.grant_ai_calls(spender, 30)

        refused(rate_limit.check_ai_call_budget, spender)
        rate_limit.check_ai_call_budget(other)


class TestASecondPaidCall:
    """one_more_ai_call, for services that do not know the user: the last one charged in this request pays."""

    @pytest.fixture
    def payer(self, real_application_modules):
        return importlib.import_module("core.ai_payer")

    @pytest.fixture
    def in_a_request(self):
        """in_a_request(function) runs it as a request of its own: what it notes ends with it."""
        return lambda function: contextvars.copy_context().run(function)

    @pytest.mark.parametrize("take", ["charge_ai_call", "grant_ai_calls"])
    def test_it_is_a_call_of_the_same_user(self, rate_limit, payer, in_a_request, take):
        user = uuid4()

        def request():
            getattr(rate_limit, take)(user)
            return payer.one_more_ai_call()

        assert in_a_request(request) is True
        assert rate_limit.grant_ai_calls(user, 100) == 28

    def test_it_is_refused_when_the_budget_has_none_left(self, rate_limit, payer, in_a_request):
        user = uuid4()
        rate_limit.grant_ai_calls(user, 29)

        def request():
            rate_limit.charge_ai_call(user)  # the last one
            return [payer.one_more_ai_call() for _ in range(2)]

        assert in_a_request(request) == [False, False]

    def test_the_user_who_was_charged_last_pays(self, rate_limit, payer, in_a_request):
        first, second = uuid4(), uuid4()

        def request():
            rate_limit.charge_ai_call(first)
            rate_limit.charge_ai_call(second)
            payer.one_more_ai_call()

        in_a_request(request)
        assert [rate_limit.grant_ai_calls(user, 100) for user in (first, second)] == [29, 28]

    def test_without_a_charge_nobody_pays(self, rate_limit, payer, in_a_request):
        """A background job, and a run, which its own budget counts as a whole."""
        user = uuid4()

        def run():
            rate_limit.charge_ai_pipeline(user)
            return payer.one_more_ai_call()

        assert (in_a_request(payer.one_more_ai_call), in_a_request(run)) == (True, True)
        assert rate_limit.grant_ai_calls(user, 100) == 30

    async def test_requests_at_the_same_time_do_not_pay_for_each_other(self, rate_limit, payer):
        users = [uuid4() for _ in range(3)]
        all_charged = asyncio.Barrier(len(users))

        async def service():
            return payer.one_more_ai_call()

        async def request(user):
            rate_limit.charge_ai_call(user)
            await all_charged.wait()
            return await asyncio.create_task(service())  # a task of the request pays like the request

        assert await asyncio.gather(*(asyncio.create_task(request(user)) for user in users)) == [True] * 3
        assert [rate_limit.grant_ai_calls(user, 100) for user in users] == [28] * 3


class TestWhenTheCountersCannotBeReached:
    """
    Fail closed: a storage that raises must not open the AI routes to anyone. (The limiter's own
    counts in memory when Redis fails: test_limits_without_redis.py.)
    """

    @pytest.fixture
    def broken(self, rate_limit, monkeypatch):
        """
        The limiter's storage is down: every read and write of a counter raises. The budgets'
        counter (moving windows) reads and writes it with acquire_entry and get_moving_window;
        incr and get, which fixed windows use, are broken too, so the storage is down whatever
        strategy reads it.
        """

        def unreachable(*args, **kwargs):
            raise ConnectionError(f"Error 111 connecting to {STORAGE_SECRET}. Connection refused.")

        storage = rate_limit.limiter.limiter.storage
        for method in ("acquire_entry", "get_moving_window", "incr", "get"):
            monkeypatch.setattr(storage, method, unreachable)
        logger = MagicMock()
        monkeypatch.setattr(rate_limit, "logger", logger)
        return logger

    def test_a_charge_is_refused(self, rate_limit, broken):
        for charge in (rate_limit.charge_ai_pipeline, rate_limit.charge_ai_call):
            exc = refused(charge, uuid4())
            assert (exc.status_code, exc.detail) == (429, rate_limit.RATE_LIMITED_MESSAGE)
            assert retry_after(exc) == 60

    def test_a_check_is_refused(self, rate_limit, broken):
        exc = refused(rate_limit.check_ai_call_budget, uuid4())

        assert (exc.status_code, exc.detail) == (429, rate_limit.RATE_LIMITED_MESSAGE)
        assert retry_after(exc) == 60
        logged = repr(broken.warning.call_args)
        assert "ConnectionError" in logged
        assert "s3cret" not in logged and "cache.internal" not in logged

    def test_nothing_is_granted(self, rate_limit, broken):
        assert rate_limit.grant_ai_calls(uuid4()) == 0
        assert rate_limit.grant_ai_calls(uuid4(), 5) == 0
        assert rate_limit.ai_pipeline_allowed(uuid4()) is False

    def test_a_second_call_is_refused(self, rate_limit, broken):
        payer = importlib.import_module("core.ai_payer")

        def request():
            rate_limit.grant_ai_calls(uuid4())
            return payer.one_more_ai_call()

        assert contextvars.copy_context().run(request) is False

    def test_the_log_names_the_error_class_not_its_text(self, rate_limit, broken):
        refused(rate_limit.charge_ai_call, uuid4())

        assert broken.warning.call_count == 1
        logged = repr(broken.warning.call_args)
        assert "ConnectionError" in logged
        assert "s3cret" not in logged and "cache.internal" not in logged


def test_everything_is_granted_while_the_limiter_is_off(rate_limit, monkeypatch):
    """limiter.enabled switches slowapi's own limits off; the budgets follow it."""
    user = uuid4()
    monkeypatch.setattr(rate_limit.limiter, "enabled", False)

    for _ in range(50):
        rate_limit.charge_ai_pipeline(user)
        rate_limit.charge_ai_call(user)
    assert rate_limit.grant_ai_calls(user, 500) == 500
    assert rate_limit.ai_pipeline_allowed(user) is True

    # And nothing was counted meanwhile.
    monkeypatch.setattr(rate_limit.limiter, "enabled", True)
    assert rate_limit.grant_ai_calls(user, 500) == 30


def test_a_check_passes_while_the_limiter_is_off(rate_limit, monkeypatch):
    user = uuid4()
    rate_limit.grant_ai_calls(user, 30)
    refused(rate_limit.check_ai_call_budget, user)

    monkeypatch.setattr(rate_limit.limiter, "enabled", False)

    rate_limit.check_ai_call_budget(user)


# ---------------------------------------------------------------------------
# Moving windows (2026-12-21)
# ---------------------------------------------------------------------------

MINUTE = 60
HOUR = 60 * MINUTE
# Where the stand-in clock starts: 2001-09-09, long past. A unit counted at its times is expired
# by the real clock, and the expiry timers of this process's other memory storages, which read
# the stand-in while it is in place, find nothing of theirs expired at its times.
T0 = 1_000_000_000.0


class Clock:
    """time.time() for limits' memory storage and for core.rate_limit: it stands still until a test moves it."""

    def __init__(self, now: float):
        self.now = now

    def time(self) -> float:
        return self.now


def units_granted(rate_limit, budget: str, user, wanted: int) -> int:
    """
    How many of `wanted` units of `budget` ("pipeline", "call") the user is granted now, and
    spends: runs one at a time (ai_pipeline_allowed), calls all at once (grant_ai_calls, which
    reads the windows first).
    """
    if budget == "pipeline":
        count = 0
        while count < wanted and rate_limit.ai_pipeline_allowed(user):
            count += 1
        return count
    return rate_limit.grant_ai_calls(user, wanted)


class TestMovingWindows:
    """
    A window holds the units of the last minute, or of the last hour: each unit leaves it a
    window's length after it was counted. As fixed windows, which start at a user's first unit
    and end a window's length later, the budgets let a user spend 40 runs at the end of one hour
    window and 40 more at the start of the next: about 80 within an hour against "40/hour".
    """

    @pytest.fixture
    def clock(self, rate_limit, monkeypatch):
        """
        One stand-in clock, at T0, for the counters (limits.storage.memory takes every unit's
        time from time.time()) and for core.rate_limit (Retry-After). Nothing that ran on it is
        left afterwards: the storage's expiry timer, a thread that reads the same clock, is
        waited for, and the units counted at its times are cleared, before the real clock is
        back. (The rate_limit fixture clears the counters again.)
        """
        memory = importlib.import_module("limits.storage.memory")
        storage = rate_limit.limiter.limiter.storage
        assert isinstance(storage, memory.MemoryStorage)  # these tests run without Redis
        stand_in = Clock(T0)
        with monkeypatch.context() as patched:
            patched.setattr(memory, "time", stand_in)
            patched.setattr(rate_limit, "time", stand_in)
            yield stand_in
            storage.timer.join()
            rate_limit.limiter.reset()

    def test_the_budgets_count_moving_windows_in_the_limiters_storage(self, rate_limit):
        from limits.strategies import MovingWindowRateLimiter

        counter = rate_limit._budget_counter()

        assert isinstance(counter, MovingWindowRateLimiter)
        # The storage slowapi's limits use: Redis when it is reachable, so shared by every worker.
        assert counter.storage is rate_limit.limiter.limiter.storage

    def test_an_hour_holds_the_units_of_the_last_hour_not_those_since_the_first(self, rate_limit, clock, monkeypatch):
        """The finding's case, on an hour alone: one run at t0, 39 at t0 + 52 minutes."""
        monkeypatch.setattr(rate_limit, "AI_PIPELINE_RATE_LIMIT", "40/hour")
        user = uuid4()
        assert units_granted(rate_limit, "pipeline", user, 1) == 1
        clock.now = T0 + 52 * MINUTE
        assert units_granted(rate_limit, "pipeline", user, 39) == 39

        clock.now = T0 + HOUR + 1  # the run of t0 has left the hour; the 39 have not

        # A fixed window had ended here: 40 more, 79 within eight minutes.
        assert units_granted(rate_limit, "pipeline", user, 40) == 1
        # The next one waits for the oldest of the 39 to leave: 52 minutes less a second.
        assert retry_after(refused(rate_limit.charge_ai_pipeline, user)) == 52 * MINUTE - 1

    @pytest.mark.parametrize("budget", ["pipeline", "call"])
    def test_a_unit_leaves_its_window_a_windows_length_after_it_was_counted_not_before(
        self, rate_limit, clock, monkeypatch, budget
    ):
        monkeypatch.setattr(
            rate_limit, "AI_PIPELINE_RATE_LIMIT" if budget == "pipeline" else "AI_CALL_RATE_LIMIT", "2/minute"
        )
        user = uuid4()
        assert units_granted(rate_limit, budget, user, 1) == 1  # t0
        clock.now = T0 + 30
        assert units_granted(rate_limit, budget, user, 1) == 1  # t0 + 30

        clock.now = T0 + 59.9
        assert units_granted(rate_limit, budget, user, 5) == 0  # both are still in the minute
        clock.now = T0 + 60.1
        assert units_granted(rate_limit, budget, user, 5) == 1  # the unit of t0 has left, that of t0 + 30 has not
        clock.now = T0 + 89.9
        assert units_granted(rate_limit, budget, user, 5) == 0
        clock.now = T0 + 90.1
        assert units_granted(rate_limit, budget, user, 5) == 1  # the unit of t0 + 30 has left

    def test_a_refused_charge_waits_until_the_oldest_unit_of_the_window_leaves_it(self, rate_limit, clock, monkeypatch):
        monkeypatch.setattr(rate_limit, "AI_PIPELINE_RATE_LIMIT", "2/minute")
        user = uuid4()
        rate_limit.charge_ai_pipeline(user)  # t0: leaves at t0 + 60
        clock.now = T0 + 40
        rate_limit.charge_ai_pipeline(user)  # leaves at t0 + 100
        clock.now = T0 + 65
        rate_limit.charge_ai_pipeline(user)  # the unit of t0 has left, so there is room; leaves at t0 + 125
        clock.now = T0 + 70

        exc = refused(rate_limit.charge_ai_pipeline, user)

        # The oldest unit in the window is the one of t0 + 40: it leaves in 30 seconds.
        assert retry_after(exc) == 30

    def test_a_check_says_when_the_oldest_call_leaves_and_passes_once_it_has(self, rate_limit, clock, monkeypatch):
        monkeypatch.setattr(rate_limit, "AI_CALL_RATE_LIMIT", "2/minute")
        user = uuid4()
        rate_limit.charge_ai_call(user)  # t0: leaves at t0 + 60
        clock.now = T0 + 40
        rate_limit.charge_ai_call(user)  # leaves at t0 + 100
        clock.now = T0 + 50

        assert retry_after(refused(rate_limit.check_ai_call_budget, user)) == 10

        clock.now = T0 + 60.1
        rate_limit.check_ai_call_budget(user)  # the call of t0 has left the minute
        assert units_granted(rate_limit, "call", user, 5) == 1  # and the check took nothing of it

    @pytest.mark.parametrize("ask", ["charge_ai_call", "check_ai_call_budget"])
    def test_with_both_windows_spent_the_wait_is_the_longer_one(self, rate_limit, clock, monkeypatch, ask):
        monkeypatch.setattr(rate_limit, "AI_CALL_RATE_LIMIT", "2/minute;4/hour")
        user = uuid4()
        assert units_granted(rate_limit, "call", user, 2) == 2  # t0
        clock.now = T0 + 61
        assert units_granted(rate_limit, "call", user, 2) == 2  # spends the minute again, and the hour with it
        clock.now = T0 + 70

        exc = refused(getattr(rate_limit, ask), user)

        # The minute has room at t0 + 121, the hour only when the calls of t0 leave it.
        assert retry_after(exc) == HOUR - 70
        clock.now = T0 + HOUR + 0.1
        getattr(rate_limit, ask)(user)  # no longer refused


# ---------------------------------------------------------------------------
# core/uploads.py
# ---------------------------------------------------------------------------


class Upload:
    """What read_image_upload uses of a starlette UploadFile."""

    def __init__(self, data: bytes, content_type: str | None, size: object = "its length"):
        self._data = data
        self.content_type = content_type
        self.size = len(data) if size == "its length" else size
        self.reads: list[int] = []

    async def read(self, size: int = -1) -> bytes:
        self.reads.append(size)
        return self._data if size < 0 else self._data[:size]


@pytest.fixture
def uploads(real_application_modules, monkeypatch):
    module = importlib.import_module("core.uploads")
    monkeypatch.setattr(module, "MAX_IMAGE_BYTES", 16)  # the bound, small enough to write out
    return module


def test_the_image_bound_is_ten_megabytes(real_application_modules):
    assert importlib.import_module("core.uploads").MAX_IMAGE_BYTES == 10 * 1024 * 1024


class TestReadImageUpload:
    async def test_an_image_is_returned_with_its_type(self, uploads):
        upload = Upload(b"\x89PNG\r\n\x1a\n", "image/png")

        assert await uploads.read_image_upload(upload) == (b"\x89PNG\r\n\x1a\n", "png")

    @pytest.mark.parametrize(
        ("data", "content_type", "image_type"),
        [
            (b"\x89PNG\r\n\x1a\n", "IMAGE/PNG", "png"),
            (b"\x89PNG\r\n\x1a\n", "image/x-png", "png"),
            (b"\xff\xd8\xff\xe0", "image/jpeg; charset=binary", "jpeg"),
            (b"\xff\xd8\xff\xe1", "image/pjpeg", "jpeg"),
            (b"\xff\xd8\xff\xdb", "image/png", "jpeg"),
            (b"RIFF\x04\x00\x00\x00WEBP", "image/webp", "webp"),
            (b"RIFF\x04\x00\x00\x00WEBP", "image/*", "webp"),
        ],
    )
    async def test_the_type_is_the_one_the_bytes_say(self, uploads, data, content_type, image_type):
        assert await uploads.read_image_upload(Upload(data, content_type)) == (data, image_type)

    @pytest.mark.parametrize(
        "data",
        [
            b"",
            b"\x89PNG",
            b"\xff\xd8",
            b"RIFF\x04\x00\x00\x00WAVE",
            b"BM\x00\x00",
            b"\x00\x00\x00\x18ftypheic",
            b"<svg/>",
            b"GIF87a",
            b"GIF89a",
        ],
        ids=["empty", "png-cut-off", "jpeg-cut-off", "wav", "bmp", "heic", "svg", "gif-87", "gif-89"],
    )
    async def test_a_file_that_only_says_it_is_an_image_is_refused(self, uploads, data):
        with pytest.raises(HTTPException) as caught:
            await uploads.read_image_upload(Upload(data, "image/png"))

        assert (caught.value.status_code, caught.value.detail) == (400, uploads.NOT_AN_IMAGE)

    @pytest.mark.parametrize(
        "content_type",
        [
            None,
            "",
            "application/pdf",
            "text/html",
            "application/octet-stream",
            "application/png",
        ],
    )
    async def test_a_file_that_is_not_an_image_is_refused_unread(self, uploads, content_type):
        upload = Upload(b"%PDF-1.7", content_type)

        with pytest.raises(HTTPException) as caught:
            await uploads.read_image_upload(upload)

        assert (caught.value.status_code, caught.value.detail) == (400, uploads.NOT_AN_IMAGE)
        assert upload.reads == []

    async def test_an_image_of_exactly_the_bound_passes(self, uploads):
        data = b"\x89PNG\r\n\x1a\n" + b"x" * 8

        assert await uploads.read_image_upload(Upload(data, "image/png")) == (data, "png")

    async def test_an_upload_the_framework_counted_as_too_large_is_refused_unread(self, uploads):
        upload = Upload(b"x" * 17, "image/png")

        with pytest.raises(HTTPException) as caught:
            await uploads.read_image_upload(upload)

        assert (caught.value.status_code, caught.value.detail) == (400, uploads.IMAGE_TOO_LARGE)
        assert upload.reads == []

    @pytest.mark.parametrize("size", [None, 3, "17"], ids=["no-size", "a-size-too-small", "a-size-that-is-text"])
    async def test_without_a_size_to_trust_no_more_than_the_bound_is_read(self, uploads, size):
        upload = Upload(b"x" * 5000, "image/png", size=size)

        with pytest.raises(HTTPException) as caught:
            await uploads.read_image_upload(upload)

        assert (caught.value.status_code, caught.value.detail) == (400, uploads.IMAGE_TOO_LARGE)
        assert upload.reads == [17]  # one byte more than the bound, never the whole upload


# ---------------------------------------------------------------------------
# Length bounds of the texts that go into prompts
# ---------------------------------------------------------------------------


@pytest.fixture
def schemas(real_application_modules):
    return SimpleNamespace(
        sentiment=importlib.import_module("schemas.sentiment"),
        support=importlib.import_module("schemas.ai_support"),
        market_trends=importlib.import_module("schemas.market_trends"),
    )


class TestSentimentBounds:
    def test_a_text_is_at_most_5000_characters(self, schemas):
        """What the analyze dialog allows (frontend analyze-modal.tsx, maxLength 5000)."""
        s = schemas.sentiment
        assert s.TEXT_MAX_LENGTH == 5000
        s.SentimentAnalyzeRequest(text="x" * 5000)
        s.SentimentBulkItem(text="x" * 5000)

        for model in (s.SentimentAnalyzeRequest, s.SentimentBulkItem):
            with pytest.raises(ValidationError):
                model(text="x" * 5001)

    def test_a_bulk_request_carries_at_most_50_texts(self, schemas):
        s = schemas.sentiment
        assert s.BULK_MAX_ITEMS == 50
        item = {"text": "Great product"}
        assert len(s.SentimentBulkRequest(items=[item] * 50).items) == 50

        with pytest.raises(ValidationError):
            s.SentimentBulkRequest(items=[item] * 51)

    def test_an_empty_bulk_request_is_still_valid(self, schemas):
        assert schemas.sentiment.SentimentBulkRequest(items=[]).items == []

    @pytest.mark.parametrize(("field", "bound"), [("source", 50), ("author", 255), ("url", 2048)])
    def test_the_other_texts_are_bounded(self, schemas, field, bound):
        s = schemas.sentiment
        for model in (s.SentimentAnalyzeRequest, s.SentimentBulkItem):
            model(text="ok", **{field: "x" * bound})
            with pytest.raises(ValidationError):
                model(text="ok", **{field: "x" * (bound + 1)})


class TestSupportChatBounds:
    def test_the_history_is_at_most_50_messages(self, schemas):
        s = schemas.support
        turn = {"role": "user", "content": "Hello"}
        assert len(s.SupportChatRequest(message="Hi", conversation_history=[turn] * 50).conversation_history) == 50

        with pytest.raises(ValidationError):
            s.SupportChatRequest(message="Hi", conversation_history=[turn] * 51)

    def test_the_topic_is_at_most_100_characters(self, schemas):
        s = schemas.support
        s.SupportChatRequest(message="Hi", topic="x" * 100)

        with pytest.raises(ValidationError):
            s.SupportChatRequest(message="Hi", topic="x" * 101)


class TestMarketTrendsBounds:
    @pytest.mark.parametrize("field", ["category", "source"])
    def test_a_filter_is_at_most_50_characters(self, schemas, field):
        s = schemas.market_trends
        s.MarketTrendsRequest(**{field: "x" * 50})

        with pytest.raises(ValidationError):
            s.MarketTrendsRequest(**{field: "x" * 51})

    def test_at_most_50_trends_are_asked_for(self, schemas):
        """The prompt asks the model for `limit` products, and its answer has no other bound."""
        s = schemas.market_trends
        assert s.MarketTrendsRequest(limit=50).limit == 50

        with pytest.raises(ValidationError):
            s.MarketTrendsRequest(limit=51)
