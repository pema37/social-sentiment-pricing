"""
What the AI providers may cost in a day, all accounts together, is bounded (BUG-709, 2026-12-31).

The budgets (test_ai_budgets.py) bound one account, and anybody can open another one. The job that
scores posts in the background counted against nobody. core/ai_spend.py counts what each answer of a
provider cost. Checked here, on the real modules with the limiter's in-memory storage:

  * the day's total, the half of it that is the most for one account, the quarter after which the
    background job stops, and the new day at midnight UTC;
  * what the owner hears of it;
  * what an answer costs: Gemini's, whole and as a stream, and OpenAI's;
  * that every entry point of services/ai_generator.py leaves the providers alone once it is spent;
  * that the budgets refuse the account that has used its half, and nobody else.

What the routes answer then is checked on every AI route in test_ai_routes_hold_no_connection.py, and
the scoring job in test_mention_scoring_time.py. Nothing is sent over the network.
"""

import contextvars
import importlib
import importlib.util
import inspect
import logging
from contextlib import aclosing
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from google.genai import types
from openai.types import CompletionUsage

# The first test pays for importing the application modules.
pytestmark = pytest.mark.timeout(300)

DOLLAR = 1_000_000  # in millionths, as the counts are
HOUR = 60 * 60

# What a storage error may say: its URL, password included. Never in a log line.
STORAGE_SECRET = "redis://default:s3cret-pw@cache.internal:6379/0"


@pytest.fixture
def rate_limit(real_application_modules):
    """core.rate_limit on its in-memory storage, with every counter cleared before and after."""
    module = importlib.import_module("core.rate_limit")
    module.limiter.reset()
    yield module
    module.limiter.reset()


@pytest.fixture
def spend(rate_limit, monkeypatch):
    """
    core.ai_spend at eight in the morning, UTC, with a total of 8 dollars. `spend.at(hour)` sets the clock, in hours
    from that midnight.
    """
    module = importlib.import_module("core.ai_spend")
    module._account.set(None)  # a test before this one may have charged someone
    monkeypatch.setattr(module, "DOLLARS_PER_DAY", 8)
    midnight = datetime(2027, 1, 15, tzinfo=UTC).timestamp()
    clock = SimpleNamespace(now=midnight + 8 * HOUR)
    monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock.now))
    monkeypatch.setattr(module, "at", lambda hour: setattr(clock, "now", midnight + hour * HOUR), raising=False)
    return module


@pytest.fixture
def in_a_request():
    """in_a_request(function, *args): each test's calls share one request's context, and leave nothing behind."""
    return contextvars.copy_context().run


@pytest.fixture
def broken(rate_limit, monkeypatch):
    """A storage that cannot count."""

    def fail(*_args, **_kwargs):
        raise ConnectionError(f"cannot reach {STORAGE_SECRET}")

    storage = rate_limit.limiter.limiter.storage
    for name in ("get", "incr"):
        monkeypatch.setattr(storage, name, fail)


def told(caplog) -> list[tuple[str, str]]:
    """The level and the text of what core.ai_spend logged since the last call."""
    lines = [(record.levelname, record.getMessage()) for record in caplog.records if record.name == "core.ai_spend"]
    caplog.clear()
    return lines


# ---------------------------------------------------------------------------
# The day's total
# ---------------------------------------------------------------------------


def test_the_numbers(spend, settings, monkeypatch):
    """
    Changing one is a decision. Google stops an account of its first paid tier at 250 dollars a month, for all projects
    that are billed together: production and staging, each with a total of its own. A tenth is for what the count misses.
    """
    dollars = {}
    for name in ("production", "staging", "development"):
        monkeypatch.setattr(settings, "ENVIRONMENT", name)
        spec = importlib.util.spec_from_file_location(f"ai_spend_in_{name}", spend.__file__)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        dollars[name] = module.DOLLARS_PER_DAY

    assert dollars == {"production": 5, "staging": 2, "development": 2}
    assert 31 * (dollars["production"] + dollars["staging"]) <= 0.9 * 250

    prices = importlib.import_module("services.ai_generator")
    assert (prices.GEMINI_PRICE, prices.OPENAI_PRICE) == ((1.5, 7.5), (0.1, 0.5))


class TestTheDaysTotal:
    def test_providers_may_be_asked_until_it_is_spent(self, spend):
        assert spend.ai_spend_left()
        spend.count_ai_spend(8 * DOLLAR - 1)
        assert spend.ai_spend_left()

        spend.count_ai_spend(1)

        assert not spend.ai_spend_left()

    def test_the_background_job_stops_at_a_quarter(self, spend, in_a_request):
        """With one account's half that is not all of it: something is left for the others."""
        spend.count_ai_spend(2 * DOLLAR - 1)
        assert spend.background_ai_spend_left()

        spend.count_ai_spend(1)

        assert not spend.background_ai_spend_left()
        spender, other = uuid4(), uuid4()
        in_a_request(spend.set_ai_account, spender)
        in_a_request(spend.count_ai_spend, 4 * DOLLAR)
        assert not spend.account_ai_spend_left(spender)
        assert spend.ai_spend_left()
        assert spend.account_ai_spend_left(other)

    def test_an_account_stops_at_half(self, spend, in_a_request):
        spender, other = uuid4(), uuid4()
        in_a_request(spend.set_ai_account, spender)
        in_a_request(spend.count_ai_spend, 4 * DOLLAR - 1)
        assert spend.account_ai_spend_left(spender)

        in_a_request(spend.count_ai_spend, 1)

        assert not spend.account_ai_spend_left(spender)
        assert not spend.account_ai_spend_left(str(spender))
        assert spend.account_ai_spend_left(other)
        assert spend.ai_spend_left()

    def test_whether_it_is_known_to_be_spent(self, spend):
        """What core/sentry.py asks."""
        spend.count_ai_spend(8 * DOLLAR - 1)
        assert not spend.ai_day_is_spent()

        spend.count_ai_spend(1)

        assert spend.ai_day_is_spent()

    def test_what_nobody_was_charged_for_counts_for_all_only(self, spend):
        """The background job, and the probe of the autonomous pipeline's health route."""
        spend.count_ai_spend(DOLLAR)

        assert spend._spent("all") == DOLLAR
        assert spend._spent("None") == 0

    def test_a_new_day_begins_at_midnight_utc(self, spend, in_a_request):
        user = uuid4()
        in_a_request(spend.set_ai_account, user)
        spend.at(23.9999)
        in_a_request(spend.count_ai_spend, 8 * DOLLAR)
        assert not spend.ai_spend_left()
        assert not spend.account_ai_spend_left(user)

        spend.at(24)

        assert spend.ai_spend_left()
        assert spend.background_ai_spend_left()
        assert spend.account_ai_spend_left(user)

    @pytest.mark.parametrize(("hour", "left"), [(0, 24 * HOUR), (8, 16 * HOUR), (23.9999, 1), (24, 24 * HOUR)])
    def test_the_time_left(self, spend, hour, left):
        spend.at(hour)
        assert spend.seconds_left_today() == left

    def test_the_counts_outlast_the_day_and_not_the_next(self, rate_limit, spend, monkeypatch):
        """They are kept for 24 hours from the day's first answer on."""
        kept = []
        storage = rate_limit.limiter.limiter.storage
        monkeypatch.setattr(storage, "incr", lambda key, expiry, amount=1: kept.append((key, expiry, amount)) or 1)

        spend.count_ai_spend(7)

        assert kept == [("ai-spend/2027-01-15/all", 24 * HOUR, 7)]

    @pytest.mark.parametrize("cost", [0, 0.4, -5])
    def test_nothing_is_not_counted(self, rate_limit, spend, monkeypatch, cost):
        monkeypatch.setattr(rate_limit.limiter.limiter.storage, "incr", lambda *_: pytest.fail("counted"))
        spend.count_ai_spend(cost)

    def test_nothing_is_counted_or_refused_while_the_limiter_is_off(self, rate_limit, spend, monkeypatch):
        user = uuid4()
        spend.count_ai_spend(8 * DOLLAR)
        monkeypatch.setattr(rate_limit.limiter, "enabled", False)

        assert spend.ai_spend_left()
        assert not spend.ai_day_is_spent()
        assert spend.background_ai_spend_left()
        assert spend.account_ai_spend_left(user)
        assert rate_limit.grant_ai_calls(user, 3) == 3
        spend.count_ai_spend(DOLLAR)

        monkeypatch.setattr(rate_limit.limiter, "enabled", True)
        assert spend._spent("all") == 8 * DOLLAR


class TestWhenTheCountCannotBeReached:
    """Not when Redis fails: the storage counts in memory then (test_limits_without_redis.py)."""

    def test_no_provider_is_asked(self, spend, broken, caplog):
        assert not spend.ai_spend_left()
        assert not spend.background_ai_spend_left()

        lines = told(caplog)
        assert [level for level, _ in lines] == ["WARNING", "WARNING"]
        assert all("ConnectionError" in text and "s3cret-pw" not in text for _, text in lines)
        assert not spend.ai_day_is_spent(), "nobody has been told so"

    def test_an_answer_is_given_although_it_cannot_be_counted(self, spend, broken, caplog):
        spend.count_ai_spend(DOLLAR)

        [(level, text)] = told(caplog)
        assert level == "WARNING"
        assert "ConnectionError" in text
        assert "s3cret-pw" not in text


# ---------------------------------------------------------------------------
# What the owner hears: Sentry gets the error lines
# ---------------------------------------------------------------------------


class TestWhatTheOwnerHears:
    @pytest.fixture(autouse=True)
    def every_level(self, caplog):
        caplog.set_level(logging.INFO, logger="core.ai_spend")

    def test_one_error_at_half_and_one_at_the_end(self, spend, caplog):
        steps = []
        for _ in range(20):  # half a dollar each: 10 in all
            spend.count_ai_spend(DOLLAR / 2)
            steps.append(told(caplog))

        assert [number for number, lines in enumerate(steps, 1) if lines] == [2, 4, 6, 8, 10, 12, 14, 16, 18, 20]
        assert all(len(lines) <= 1 for lines in steps)
        errors = {number: lines[0][1] for number, lines in enumerate(steps, 1) if lines and lines[0][0] == "ERROR"}
        assert set(errors) == {8, 16}
        assert errors[8] == "Half of the day's total for AI is spent (8 dollars, all accounts together)"
        assert errors[16] == (
            "The day's total for AI is spent (8 dollars, all accounts together): no provider is asked until midnight UTC"
        )
        assert steps[1] == [("INFO", "AI answers have cost 1 dollars today")]
        assert steps[19] == [("INFO", "AI answers have cost 10 dollars today")]

    def test_an_answer_that_passes_both_marks_is_told_once(self, spend, caplog):
        spend.count_ai_spend(9 * DOLLAR)

        [(level, text)] = told(caplog)
        assert level == "ERROR"
        assert text.startswith("The day's total for AI is spent")

    def test_each_day_is_told_of(self, spend, caplog):
        spend.count_ai_spend(8 * DOLLAR)
        spend.at(24)
        told(caplog)

        spend.count_ai_spend(8 * DOLLAR)

        assert [level for level, _ in told(caplog)] == ["ERROR"]

    def test_the_account_that_used_half_is_named_once(self, spend, in_a_request, caplog):
        user = uuid4()
        in_a_request(spend.set_ai_account, user)

        in_a_request(spend.count_ai_spend, 4 * DOLLAR)
        in_a_request(spend.count_ai_spend, 10)

        lines = told(caplog)
        assert [level for level, _ in lines] == ["ERROR", "WARNING"]
        assert str(user) in lines[1][1]


# ---------------------------------------------------------------------------
# What an answer costs
# ---------------------------------------------------------------------------

GEMINI_USAGE = types.GenerateContentResponseUsageMetadata(
    prompt_token_count=1000,
    cached_content_token_count=400,  # of the 1,000
    tool_use_prompt_token_count=200,
    candidates_token_count=300,
    thoughts_token_count=500,
    total_token_count=2000,
)
GEMINI_COST = 1200 * 1.5 + 800 * 7.5
OPENAI_USAGE = CompletionUsage(prompt_tokens=1000, completion_tokens=200, total_tokens=1200)
OPENAI_COST = 1000 * 0.1 + 200 * 0.5


def gemini_answer(text="Fine.", usage=GEMINI_USAGE, reason="STOP"):
    return SimpleNamespace(text=text, usage_metadata=usage, candidates=[SimpleNamespace(finish_reason=reason)])


def openai_answer(usage=OPENAI_USAGE):
    choice = SimpleNamespace(message=SimpleNamespace(content="Fine."), finish_reason="stop")
    return SimpleNamespace(choices=[choice], usage=usage)


class Providers:
    """The clients of both. `gemini` and `openai` are the answer of each: what is returned, or an error; for a
    stream of Gemini's its chunks, where an error is one that breaks it off."""

    def __init__(self):
        self.asked: list[str] = []
        self.gemini, self.openai = gemini_answer(), openai_answer()
        self.chunks = [gemini_answer("Fi", usage=None), gemini_answer("ne.")]
        models = SimpleNamespace(generate_content=self._gemini, generate_content_stream=self._gemini_stream)
        self.gemini_client = SimpleNamespace(aio=SimpleNamespace(models=models))
        self.openai_client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=self._openai)),
            with_options=lambda **_options: self.openai_client,
        )

    def _answer(self, provider):
        self.asked.append(provider)
        answer = getattr(self, provider)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def _gemini(self, **_request):
        return self._answer("gemini")

    async def _openai(self, **_request):
        return self._answer("openai")

    async def _gemini_stream(self, **_request):
        self.asked.append("gemini")

        async def stream():
            for chunk in self.chunks:
                if isinstance(chunk, Exception):
                    raise chunk
                yield chunk

        return stream()


@pytest.fixture
def ai(spend, monkeypatch):
    """services.ai_generator's singleton, with the stand-ins for its clients in `ai.providers`."""
    service = importlib.import_module("services.ai_generator").ai_generator
    providers = Providers()
    monkeypatch.setattr(service, "gemini_client", providers.gemini_client)
    monkeypatch.setattr(service, "_using_new_api", True)
    monkeypatch.setattr(service, "openai_client", providers.openai_client)
    monkeypatch.setattr(service, "providers", providers, raising=False)
    return service


async def read(stream):
    async with aclosing(stream) as chunks:
        return [chunk async for chunk in chunks]


class TestWhatAnAnswerCosts:
    async def test_geminis(self, ai, spend):
        """What it reads, a tool's results among it, and what it writes, its thoughts among it."""
        assert await ai.generate_text("Answer.", "How?") == ("Fine.", "gemini")

        assert spend._spent("all") == GEMINI_COST == 7800
        assert ai.providers.asked == ["gemini"]

    async def test_openais(self, ai, spend):
        assert await ai.generate_openai_chat([{"role": "user", "content": "How?"}]) == "Fine."

        assert spend._spent("all") == OPENAI_COST == 200

    async def test_a_stream_costs_what_its_last_chunk_says(self, ai, spend):
        """The counts of a chunk are those of the answer up to it."""
        so_far = types.GenerateContentResponseUsageMetadata(prompt_token_count=1000, thoughts_token_count=20)
        ai.providers.chunks = [gemini_answer("Fi", usage=so_far), gemini_answer("ne."), gemini_answer("", usage=None)]

        assert await read(ai.stream_content("How?")) == ["Fi", "ne."]

        assert spend._spent("all") == GEMINI_COST

    async def test_a_stream_that_is_left_early_costs_what_it_said_until_then(self, ai, spend):
        ai.providers.chunks = [gemini_answer("Fi"), gemini_answer("ne.")]

        async with aclosing(ai.stream_content("How?")) as texts:
            assert await anext(texts) == "Fi"

        assert spend._spent("all") == GEMINI_COST

    async def test_a_stream_costs_the_account_it_was_opened_for(self, ai, spend, rate_limit):
        """When its reader is gone, the garbage collector ends it, during any other request."""
        ai.providers.chunks = [gemini_answer("Fi"), gemini_answer("ne.")]
        reader, another = uuid4(), uuid4()
        rate_limit.charge_ai_call(reader)
        chunks = ai._gemini_chunks("gemini", "How?")
        await anext(chunks)
        rate_limit.charge_ai_call(another)

        await chunks.aclose()

        assert spend._spent(str(reader)) == spend._spent("all") > 0
        assert spend._spent(str(another)) == 0

    async def test_a_stream_that_breaks_off_costs_what_it_said_until_then(self, ai, spend):
        ai.providers.chunks = [gemini_answer("Fi"), ConnectionError("gone")]

        with pytest.raises(RuntimeError):
            await read(ai.stream_content("How?"))

        assert spend._spent("all") == GEMINI_COST

    async def test_an_answer_of_no_use_costs_as_much(self, ai, spend):
        """It was cut off, and OpenAI was asked after it: two paid answers."""
        ai.providers.gemini = gemini_answer("Fi", reason="MAX_TOKENS")

        assert await ai.generate_text("Answer.", "How?") == ("Fine.", "openai")

        assert spend._spent("all") == GEMINI_COST + OPENAI_COST

    async def test_a_request_without_an_answer_costs_nothing(self, ai, spend):
        ai.providers.gemini = ConnectionError("no")

        assert await ai.generate_text("Answer.", "How?") == ("Fine.", "openai")

        assert spend._spent("all") == OPENAI_COST

    async def test_an_answer_that_does_not_say_what_it_cost_is_given(self, ai, spend):
        """As the clients of other tests, which are mocks: their counts are no numbers."""
        ai.providers.gemini = SimpleNamespace(text="Fine.", candidates=None)
        assert await ai.generate_text("Answer.", "How?") == ("Fine.", "gemini")

        counts = SimpleNamespace(prompt_token_count="many", candidates_token_count=None, thoughts_token_count=True)
        ai.providers.gemini = gemini_answer(usage=counts)
        assert await ai.generate_text("Answer.", "How?") == ("Fine.", "gemini")

        assert spend._spent("all") == 0

    async def test_it_counts_for_the_account_that_was_charged(self, ai, spend, rate_limit):
        user = uuid4()
        rate_limit.charge_ai_call(user)

        await ai.generate_text("Answer.", "How?")

        assert spend._spent(str(user)) == spend._spent("all") == GEMINI_COST


# ---------------------------------------------------------------------------
# A spent day
# ---------------------------------------------------------------------------

MESSAGES = [{"role": "user", "content": "How?"}]
ENTRY_POINTS = {
    "generate_product_description": lambda ai: ai.generate_product_description("Serum"),
    "generate_text": lambda ai: ai.generate_text("Answer.", "How?"),
    "generate_content_with_config": lambda ai: ai.generate_content_with_config("How?"),
    "generate_openai_chat": lambda ai: ai.generate_openai_chat(MESSAGES),
    "stream_content": lambda ai: read(ai.stream_content("How?")),
    "stream_image_analysis": lambda ai: read(ai.stream_image_analysis(b"png", "png", "What?")),
    "stream_content_with_config": lambda ai: read(ai.stream_content_with_config("How?")),
}


class TestASpentDay:
    @pytest.fixture(params=["both", "gemini", "openai"])
    def configured(self, request, ai, monkeypatch):
        """The providers that have a key."""
        if request.param == "gemini":
            monkeypatch.setattr(ai, "openai_client", None)
        if request.param == "openai":
            monkeypatch.setattr(ai, "gemini_client", None)
        return request.param

    @pytest.mark.parametrize("ask", ENTRY_POINTS.values(), ids=ENTRY_POINTS)
    async def test_no_provider_is_asked(self, ai, spend, configured, ask, caplog):
        """The callers learn it as they learn that no provider can be reached."""
        spend.count_ai_spend(8 * DOLLAR)
        caplog.clear()

        try:
            answer = await ask(ai)
        except Exception as error:
            assert importlib.import_module("services.ai_generator").no_ai_answer(error)
        else:
            assert (configured, answer) == ("openai", [])  # a stream, without Gemini

        assert ai.providers.asked == []
        assert "trying OpenAI" not in caplog.text
        assert "OpenAI also failed" not in caplog.text
        assert "No AI provider is left" not in caplog.text

    async def test_a_price_is_explained_without_the_model(self, ai, spend, configured):
        spend.count_ai_spend(8 * DOLLAR)

        answer = await ai.generate_pricing_explanation("Serum", 40, 42)

        assert answer["ai_generated"] is False
        assert ai.providers.asked == []

    def test_these_are_all_entry_points(self, ai):
        members = {name: member for name, member in vars(type(ai)).items() if not name.startswith("_")}
        asking = {
            name
            for name, member in members.items()
            if inspect.iscoroutinefunction(member) or inspect.isasyncgenfunction(member)
        }
        assert asking == {*ENTRY_POINTS, "generate_pricing_explanation"}

    async def test_openai_is_not_asked_after_the_answer_that_spent_the_rest(self, ai, spend):
        """That one was cut off. As when the user's budget has none left for a second call (test_ai_budgets.py)."""
        ai.providers.gemini = gemini_answer("Fi", reason="MAX_TOKENS")
        spend.count_ai_spend(8 * DOLLAR - 1)

        with pytest.raises(ValueError, match="No AI service available"):
            await ai.generate_text("Answer.", "How?")

        assert ai.providers.asked == ["gemini"]

    def test_it_is_no_outage(self, ai, caplog):
        """The callers with an order of their own ask openai_may_follow, and log_no_provider_left writes the error
        line of an outage. Of a spent day the owner has heard."""
        module = importlib.import_module("services.ai_generator")
        error = module.AISpendLimitError("spent")

        assert module.openai_may_follow(error) is False
        module.log_no_provider_left("daily total test", error)

        assert caplog.records == []

    async def test_providers_are_asked_again_the_next_day(self, ai, spend):
        spend.count_ai_spend(8 * DOLLAR)
        spend.at(24)

        assert await ai.generate_text("Answer.", "How?") == ("Fine.", "gemini")


# ---------------------------------------------------------------------------
# The budgets of an account
# ---------------------------------------------------------------------------


class TestTheBudgets:
    @pytest.fixture
    def spender(self, spend, in_a_request):
        """An account that has used half of the day's total."""
        user = uuid4()
        in_a_request(spend.set_ai_account, user)
        in_a_request(spend.count_ai_spend, 4 * DOLLAR)
        return user

    @pytest.mark.parametrize("ask", ["charge_ai_call", "check_ai_call_budget", "charge_ai_pipeline"])
    def test_they_refuse_the_account_that_has_used_half(self, rate_limit, spender, ask):
        with pytest.raises(HTTPException) as caught:
            getattr(rate_limit, ask)(spender)

        assert caught.value.status_code == 429
        assert caught.value.headers["Retry-After"] == str(16 * HOUR)

    def test_they_grant_it_nothing(self, rate_limit, spender):
        assert rate_limit.grant_ai_calls(spender, 5) == 0
        assert rate_limit.ai_pipeline_allowed(str(spender)) is False

    def test_nobody_else_is_refused(self, rate_limit, spender):
        other = uuid4()
        rate_limit.charge_ai_call(other)
        rate_limit.check_ai_call_budget(other)
        rate_limit.charge_ai_pipeline(other)
        assert rate_limit.grant_ai_calls(other, 5) == 5
        assert rate_limit.ai_pipeline_allowed(other) is True

    def test_a_search_for_competitors_is_no_ai_answer(self, rate_limit, spender):
        rate_limit.charge_competitor_search(spender)  # not refused

    def test_no_call_is_granted_on_a_spent_day(self, rate_limit, spend):
        """The route goes on without the model at once, and the account keeps its calls."""
        user = uuid4()
        spend.count_ai_spend(8 * DOLLAR)
        assert rate_limit.grant_ai_calls(user, 30) == 0

        spend.at(24)

        assert rate_limit.grant_ai_calls(user, 30) == 30

    @pytest.mark.parametrize(
        "charge",
        [
            lambda module, user: module.charge_ai_call(user),
            lambda module, user: module.grant_ai_calls(user, 2),
            lambda module, user: module.charge_ai_pipeline(user),
            lambda module, user: module.ai_pipeline_allowed(str(user)),
        ],
        ids=["a call", "granted calls", "a run", "a run over a WebSocket"],
    )
    def test_the_answers_after_a_charge_count_for_its_account(self, rate_limit, spend, in_a_request, charge):
        first, second = uuid4(), uuid4()
        in_a_request(charge, rate_limit, first)
        in_a_request(spend.count_ai_spend, 5)
        in_a_request(charge, rate_limit, second)
        in_a_request(spend.count_ai_spend, 7)
        spend.count_ai_spend(100)  # another request, which charged nobody

        assert [spend._spent(who) for who in (str(first), str(second), "all")] == [5, 7, 112]
