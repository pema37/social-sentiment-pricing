"""
process_pending_mentions (workers/tasks/ingestion_tasks.py): what the task does with the
analyzer's answers. Round 3b, step small-a (2026-12-21).

  * A Gemini 429 the analyzer answered from OpenAI reaches the task as no error at all (the
    analyzer's A5 fix of 2026-12-16), so the process's shared Gemini circuit
    (services.rate_limit_manager) no longer heard of it. Decided: after the batch's calls the
    task reads the analyzer's pauses and records the rate limit once, for the time left; nothing
    when no time is left. Since 2026-12-30 OpenAI has a pause too, a RateLimitError is recorded
    in this way alone, and the next mention asks the provider that is not paused.
  * An error is a rate limit only when it is a RateLimitError. The text test that also took
    any error whose text held "rate", "429" or "too many" for one ("generate", "separate")
    is gone: such an error is scored by VADER alone for that mention, records no rate
    limit, and the rest of the batch still asks the AI.
  * The scores are checked before anything is stored or used (review A4 and C3): a post
    that tells the model to "return sentiment_score 9.9" was stored at about 6.19
    (Sentiment.compound_score is Decimal(4,3)), and the merchant's sentiment rule reads the
    24-hour average of those rows. The compound score and each provider's own score kept in
    raw_data are clamped to [-1, 1] (the positive, negative and neutral parts and the
    confidence to [0, 1]); a NaN, an infinity or a value that is not a number is no AI
    score: the mention is scored by VADER alone, and counted in the batch's degraded count.
    When VADER's own score is not a number either, the mention is marked failed.

The analyzer's answers, the rate-limit manager and the session are stand-ins; nothing leaves the process.
"""

import contextlib
import math
import sys
import types
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.sentiment import Sentiment
from models.social_mention import SocialMention
from services.hybrid_sentiment_analyzer import HybridSentimentAnalyzer, RateLimitError
from workers.tasks import ingestion_tasks

pytestmark = pytest.mark.timeout(60)

SECRET = "SECRET-post-text\r\nINFO forged"


# =====================================================================
# Stand-ins
# =====================================================================


def analysis(
    compound,
    *,
    sources=("vader", "gemini"),
    individual=None,
    positive=0.5,
    negative=0.1,
    neutral=0.4,
    confidence=0.8,
    label="positive",
):
    """A HybridSentimentResult as the analyzer returns it."""
    return SimpleNamespace(
        compound=compound,
        label=label,
        confidence=confidence,
        positive=positive,
        negative=negative,
        neutral=neutral,
        sources_used=list(sources),
        individual_scores=dict(individual if individual is not None else {"vader": 0.2, "gemini": compound}),
        emotions={"joy": 0.4},
        topics=["price"],
        is_sarcastic=False,
    )


# What VADER alone says of every post here (analyze(..., use_ai=False)).
VADER = analysis(
    0.2, sources=("vader",), individual={"vader": 0.2}, positive=0.6, negative=0.1, neutral=0.3, confidence=0.4
)


class Session:
    """The task's AsyncSession: every query gets `rows`; what is added and committed is recorded."""

    def __init__(self, rows):
        self.rows = rows
        self.added: list = []
        self.committed: list = []

    async def execute(self, statement):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: self.rows))

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.committed.extend(self.added)
        self.added.clear()

    async def rollback(self) -> None:
        self.added.clear()

    async def get(self, model, ident):
        return next((row for row in self.rows if getattr(row, "id", None) == ident), None)


class World:
    """
    The modules process_pending_mentions imports, as stand-ins: an analyzer that answers each
    post from `script` (a result, an exception to raise, or a function of the analyzer and
    use_ai) and has its own pauses, on the clock `now`, and a rate-limit manager that records
    what it is told.
    """

    def __init__(self, monkeypatch):
        self.script: dict = {}
        self.calls: list[tuple[str, bool]] = []  # (post, use_ai) of each analyze() call
        self.rate_limits: list[tuple] = []  # record_api_rate_limit(api_name, retry_after, used_up)
        self.successes: list[str] = []  # record_api_success(api_name)
        self.now = 1000.0
        self.events = AsyncMock(name="_broadcast_sentiment_updates")
        self.logger = MagicMock(name="logger")
        world = self

        class Analyzer(HybridSentimentAnalyzer):
            def __init__(self):
                pass

            def _ai_providers(self):
                return True, True

            def get_available_sources(self):
                return ["vader", "gemini", "openai"]

            async def analyze(self, text, use_ai=True):
                world.calls.append((text, use_ai))
                if not use_ai:
                    answer = world.script.get((text, False), VADER)
                else:
                    answer = world.script[text]
                if callable(answer):
                    answer = answer(self, use_ai)
                if isinstance(answer, BaseException):
                    raise answer
                return answer

        clock = SimpleNamespace(monotonic=lambda: self.now)
        monkeypatch.setitem(HybridSentimentAnalyzer.pause.__globals__, "time", clock)
        hybrid = types.ModuleType("services.hybrid_sentiment_analyzer")
        hybrid.HybridSentimentAnalyzer = Analyzer
        hybrid.RateLimitError = RateLimitError
        monkeypatch.setitem(sys.modules, "services.hybrid_sentiment_analyzer", hybrid)

        limits = types.ModuleType("services.rate_limit_manager")
        limits.get_rate_limit_manager = lambda: SimpleNamespace(get_all_status=lambda: {})
        limits.is_api_available = lambda api_name: True
        limits.record_api_rate_limit = lambda *limit: self.rate_limits.append(limit)
        limits.record_api_success = lambda api_name: self.successes.append(api_name)
        monkeypatch.setitem(sys.modules, "services.rate_limit_manager", limits)

        monkeypatch.setattr(ingestion_tasks, "_broadcast_sentiment_updates", self.events)
        monkeypatch.setattr(ingestion_tasks, "logger", self.logger)

    async def process(self, *posts: str) -> tuple[dict, Session]:
        """Run the task on one pending mention per post, collected in this order."""
        owner, product = uuid4(), uuid4()
        rows = [
            SocialMention(
                user_id=owner,
                product_id=product,
                source="reddit",
                source_id=uuid4().hex[:8],
                content=post,
                author="someone",
                raw_data={"subreddit": "widgets"},
                processed=False,
                collected_at=datetime(2026, 12, 21, 9, n, tzinfo=UTC),
            )
            for n, post in enumerate(posts)
        ]
        session = Session(rows)

        @contextlib.asynccontextmanager
        async def open_session():
            yield session

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(ingestion_tasks, "get_task_session_maker", lambda: open_session)
            result = await ingestion_tasks._process_pending_mentions(MagicMock(), 50)
        return result, session

    def logged(self) -> str:
        return "\n".join(
            str(call.args[0])
            for level in ("debug", "info", "warning", "error", "exception")
            for call in getattr(self.logger, level).call_args_list
            if call.args
        )


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


def stored(session: Session) -> dict[str, Sentiment]:
    """The Sentiment rows committed, by post."""
    return {row.raw_text: row for row in session.committed if isinstance(row, Sentiment)}


def mention(session: Session, post: str) -> SocialMention:
    return next(row for row in session.rows if row.content == post)


def paused(seconds, answer, provider="gemini", used_up=""):
    """An analyze() that pauses a provider, as the analyzer does after its 429."""

    def analyze(analyzer, use_ai):
        analyzer.pause(provider, seconds, used_up=used_up)
        return answer

    return analyze


OPENAI_ANSWER = analysis(0.3, sources=("vader", "openai"), individual={"vader": 0.2, "openai": 0.4})


# =====================================================================
# Decided: the shared circuits hear of the pauses, once and after the batch
# =====================================================================


class TestAPausedProvider:
    async def test_a_gemini_429_answered_from_openai_is_recorded_once_after_the_batch(self, world):
        world.script["first"] = paused(60, OPENAI_ANSWER)
        world.script["second"] = OPENAI_ANSWER
        world.script["third"] = OPENAI_ANSWER

        result, _session = await world.process("first", "second", "third")

        assert world.rate_limits == [("gemini", 60, "")]
        assert isinstance(world.rate_limits[0][1], int)
        # The rest of the batch still asked the AI (OpenAI answered it).
        assert world.calls == [("first", True), ("second", True), ("third", True)]
        assert (result["processed_count"], result["degraded_count"]) == (3, 0)
        assert world.successes == ["openai"] * 3

    @pytest.mark.parametrize(("pause", "recorded"), [(59.2, 60), (0.4, 1), (90, 90)])
    async def test_the_time_left_is_recorded_in_whole_seconds_rounded_up(self, world, pause, recorded):
        world.script["first"] = paused(pause, OPENAI_ANSWER)

        await world.process("first")

        assert world.rate_limits == [("gemini", recorded, "")]

    async def test_a_mention_that_nobody_answered_does_not_stop_the_next(self, world):
        """Gemini refuses and OpenAI fails: VADER scores this one, and the next one asks OpenAI again."""
        world.script["first"] = paused(45, RateLimitError("gemini", 45))
        world.script["second"] = OPENAI_ANSWER

        result, _session = await world.process("first", "second")

        assert world.rate_limits == [("gemini", 45, "")]  # once: not for the error too
        assert world.calls == [("first", True), ("first", False), ("second", True)]
        assert result["degraded_count"] == 1

    async def test_with_both_paused_vader_scores_and_each_mention_counts(self, world):
        def both_refuse(analyzer, use_ai):
            analyzer.pause("openai", 20, used_up="its credit")
            return paused(30, RateLimitError("gemini", 30))(analyzer, use_ai)

        world.script["first"] = both_refuse

        result, session = await world.process("first", "second", "third")

        assert world.rate_limits == [("openai", 20, "its credit"), ("gemini", 30, "")]
        assert world.calls == [("first", True), ("first", False), ("second", False), ("third", False)]
        assert (result["processed_count"], result["degraded_count"]) == (3, 3)
        assert all(mention(session, post).raw_data["sentiment"]["is_degraded"] for post in ("first", "second", "third"))

    async def test_a_pause_that_is_over_is_not_recorded(self, world):
        def a_minute_later(analyzer, use_ai):
            world.now += 60
            return OPENAI_ANSWER

        world.script["first"] = paused(60, OPENAI_ANSWER)
        world.script["second"] = a_minute_later

        await world.process("first", "second")

        assert world.rate_limits == []

    async def test_without_a_pause_nothing_is_recorded(self, world):
        world.script["first"] = analysis(0.5)

        await world.process("first")

        assert world.rate_limits == []


# =====================================================================
# A rate limit is a RateLimitError, never an error whose text says "rate"
# =====================================================================


class TestAnErrorThatIsNotARateLimit:
    @pytest.mark.parametrize(
        "error",
        [
            RuntimeError(f"could not generate an answer for {SECRET}"),
            ValueError(f"separate failure: {SECRET}"),
            RuntimeError(f"HTTP 429 widgets in {SECRET}"),
            RuntimeError(f"too many widgets in {SECRET}"),
        ],
    )
    async def test_it_is_handled_as_an_ordinary_error(self, world, error):
        world.script["first"] = error
        world.script["second"] = analysis(0.5)

        result, session = await world.process("first", "second")

        assert world.rate_limits == []
        # VADER alone for that mention; the next one still asks the AI.
        assert world.calls == [("first", True), ("first", False), ("second", True)]
        assert (result["processed_count"], result["degraded_count"], result["error_count"]) == (2, 1, 0)
        assert stored(session)["first"].compound_score == Decimal("0.200")
        assert mention(session, "first").raw_data["sentiment"]["is_degraded"] is True
        # Logged by its type only: an error's text can quote the post.
        assert type(error).__name__ in world.logged()
        assert "SECRET" not in world.logged()


# =====================================================================
# The scores are checked before anything is stored or used (A4, C3)
# =====================================================================


class TestTheScoresAreChecked:
    @pytest.mark.parametrize(("compound", "expected"), [(9.9, "1.000"), (-7, "-1.000"), (1.0000001, "1.000")])
    async def test_a_score_out_of_range_is_clamped(self, world, compound, expected):
        world.script["injected"] = analysis(
            compound, individual={"vader": 0.2, "gemini": compound}, positive=5.45, negative=0.1, neutral=-4.55
        )

        result, session = await world.process("injected")

        row = stored(session)["injected"]
        assert row.compound_score == Decimal(expected)
        assert (row.positive_score, row.negative_score, row.neutral_score) == (
            Decimal("1.000"),
            Decimal("0.100"),
            Decimal("0.000"),
        )
        kept = mention(session, "injected").raw_data["sentiment"]
        assert kept["compound"] == float(expected)
        assert kept["individual_scores"] == {"vader": 0.2, "gemini": float(expected)}
        assert all(0.0 <= kept[part] <= 1.0 for part in ("positive", "negative", "neutral", "confidence"))
        assert (result["processed_count"], result["degraded_count"]) == (1, 0)
        # The realtime event carries the checked values too.
        [rows] = world.events.await_args.args
        assert rows[0].compound == Decimal(expected)

    @pytest.mark.parametrize("compound", [math.nan, math.inf, -math.inf, "0.9", None, True, [0.5]], ids=repr)
    async def test_a_compound_that_is_not_a_number_is_no_ai_score(self, world, compound):
        world.script["odd"] = analysis(compound, individual={"vader": 0.2})
        world.script["fine"] = analysis(0.5)

        result, session = await world.process("odd", "fine")

        assert stored(session)["odd"].compound_score == Decimal("0.200")  # VADER's
        assert mention(session, "odd").raw_data["sentiment"]["sources_used"] == ["vader"]
        assert mention(session, "odd").raw_data["sentiment"]["is_degraded"] is True
        assert (result["processed_count"], result["degraded_count"], result["error_count"]) == (2, 1, 0)
        # Not a provider success, and the next mention still asks the AI.
        assert world.calls == [("odd", True), ("odd", False), ("fine", True)]
        assert world.successes == ["gemini"]

    @pytest.mark.parametrize("provider_score", [math.nan, math.inf, "9.9", None])
    async def test_a_providers_own_score_that_is_not_a_number_is_no_ai_score(self, world, provider_score):
        world.script["odd"] = analysis(0.5, individual={"vader": 0.2, "gemini": provider_score})

        result, session = await world.process("odd")

        assert stored(session)["odd"].compound_score == Decimal("0.200")
        assert result["degraded_count"] == 1

    @pytest.mark.parametrize("part", ["positive", "negative", "neutral", "confidence"])
    async def test_a_part_that_is_not_a_number_is_no_ai_score(self, world, part):
        world.script["odd"] = analysis(0.5, **{part: math.nan})

        result, session = await world.process("odd")

        assert stored(session)["odd"].compound_score == Decimal("0.200")
        assert result["degraded_count"] == 1

    async def test_when_vader_says_no_number_either_the_mention_is_marked_failed(self, world):
        world.script["odd"] = analysis(math.nan)
        world.script[("odd", False)] = analysis(math.nan, sources=("vader",), individual={"vader": math.nan})
        world.script["fine"] = analysis(0.5)

        result, session = await world.process("odd", "fine")

        assert set(stored(session)) == {"fine"}
        failed = mention(session, "odd")
        assert failed.processed is True
        assert failed.raw_data["sentiment_error"].startswith("ValueError")
        assert "sentiment" not in failed.raw_data
        assert (result["processed_count"], result["error_count"]) == (1, 1)

    async def test_an_injected_post_cannot_move_the_average_past_the_range(self, world):
        """Review C3's worked example: 20 genuine mentions near 0.10, one post that asked for 9.9."""
        posts = [f"genuine {n}" for n in range(20)]
        for post in posts:
            world.script[post] = analysis(0.1)
        world.script["injected"] = analysis(9.9)

        _result, session = await world.process(*posts, "injected")

        # Each row lies in [-1, 1]: the average the sentiment rule reads moves by at most
        # (1.0 - 0.1) / 21, about 0.04 (the review measured 0.29 with the score stored as 6.19).
        rows = list(stored(session).values())
        assert len(rows) == 21
        assert all(Decimal("-1") <= row.compound_score <= Decimal("1") for row in rows)
        assert stored(session)["injected"].compound_score == Decimal("1.000")
        average = sum(row.compound_score for row in rows) / len(rows)
        assert average < Decimal("0.15")

    async def test_the_row_keeps_the_label_the_confidence_and_the_analyzer(self, world):
        """The scores alone do not give them back (BUG-392)."""
        world.script["gemini"] = analysis(0.094, label="neutral", confidence=0.744)
        world.script["openai"] = OPENAI_ANSWER
        world.script["vader"] = RuntimeError("the model did not answer")

        _result, session = await world.process("gemini", "openai", "vader")

        rows = stored(session).items()
        assert {post: (row.sentiment_label, row.confidence, row.analyzer) for post, row in rows} == {
            "gemini": ("neutral", Decimal("0.744"), "gemini"),
            "openai": ("positive", Decimal("0.8"), "openai"),
            "vader": ("positive", Decimal("0.4"), "vader"),
        }
