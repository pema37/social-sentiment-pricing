"""
The job that scores mentions keeps its time when the AI providers are slow (BUG-1110, 2026-12-29), and
asks each of them for what it can give (2026-12-30) and for what it may cost (BUG-709, 2026-12-31).

With Google's service under load a request for one mention got no answer for minutes. The job waited
for it and was cut off at its own time limit, 270 seconds: no event went out for what it had scored.
With one provider over its limit, or after one slow answer, the word list scored a whole batch that
the other provider, or the same one a second later, would have answered.

What runs here is real: the job, the analyzer, services/ai_generator.py, the circuits, the task's
database sessions (SQLite) and every time limit, on a clock that goes to the next moment at which
something happens. Only the providers' clients are stand-ins: they answer as late as a test says, or
never, and note whether a database connection was open meanwhile.
"""

import asyncio
import importlib
import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import Engine, create_engine, delete, event, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel

pytestmark = pytest.mark.timeout(300)

NEVER = 1_000_000  # seconds an answer takes
DOES_NOT_KEEP_UP = "no answer in time, or overloaded"
DAY_IS_OVER = "the day's 20 requests of the Gemini key are used up"
NO_CREDIT = "the credit or the spending limit of the OpenAI account is used up"


class Clock(asyncio.SelectorEventLoop):
    """An event loop whose time passes at once: with nothing to do before a moment comes, it goes to that
    moment. It really waits only for the database, which works in a thread."""

    def __init__(self):
        self._now = 0.0
        super().__init__()
        wait = self._selector.select

        def select(timeout=None):
            events = wait(0 if timeout else timeout)
            if timeout and not events:
                self._now += timeout
            return events

        self._selector.select = select

    def time(self):
        return self._now


class Provider:
    """A provider's client, in the shape of both libraries. `answers` is what its requests get, in turn: the
    seconds an answer takes, or an error. The last one counts for all further requests."""

    def __init__(self, job, *answers):
        self.job = job
        self.answers = list(answers)
        self.asked: list[str] = []  # the mentions, in order
        self.on_request = lambda mention: None
        self.aio = SimpleNamespace(models=SimpleNamespace(generate_content=self._gemini))
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._openai))

    def with_options(self, **_options):
        return self

    async def _gemini(self, *, contents, **_request):
        usage = SimpleNamespace(prompt_token_count=1000, candidates_token_count=200)
        return SimpleNamespace(text=await self._answer(contents), usage_metadata=usage)

    async def _openai(self, *, messages, **_request):
        answer = await self._answer(messages[-1]["content"])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=answer))])

    async def _answer(self, prompt):
        mention = re.search(r"(\S+): it broke in a day", prompt).group(1)
        self.asked.append(mention)
        self.job.connections_at_requests.append(self.job.open_connections)
        self.on_request(mention)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        await self.job.wait(answer)
        return json.dumps({"sentiment_score": -0.5, "sentiment_label": "negative"})


class Job:
    """The job with its database and its providers. `gemini` answers in a second; there is no OpenAI until
    a test sets one."""

    def __init__(self, tables, settings, path, monkeypatch):
        self.tables = tables
        self.clock = Clock()
        self.monkeypatch = monkeypatch
        self.tasks = importlib.import_module("workers.tasks.ingestion_tasks")
        self.log = MagicMock(name="logger")
        monkeypatch.setattr(self.tasks, "logger", self.log)

        # The database, as the task opens it from its address.
        importlib.import_module("models")
        monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite+aiosqlite:///{path}")
        self.database = create_engine(f"sqlite:///{path}")
        needed = (tables.User, tables.Product, tables.SocialMention, tables.Sentiment)
        SQLModel.metadata.create_all(self.database, tables=[table.__table__ for table in needed])
        self.user, self.product = uuid4(), uuid4()
        with Session(self.database) as session:
            session.add(tables.User(id=self.user, email="merchant@example.com", hashed_password="x"))
            session.commit()
        self.added = 0
        self.open_connections = 0
        self.connections_at_requests: list[int] = []
        self.statements: list[tuple] = []  # (SQL, its values) of everything the database was asked

        # The providers and what is remembered of them.
        self.ai = importlib.import_module("services.ai_generator").ai_generator
        monkeypatch.setattr(self.ai, "_using_new_api", True)
        self.gemini = self.provider("gemini", 1)
        monkeypatch.setattr(self.ai, "openai_client", None)
        circuits = self.circuits_module = importlib.import_module("services.rate_limit_manager")
        monkeypatch.setattr(circuits, "logger", self.log)
        self.start_process()

        self.events: list[int] = []  # how many mentions each sentiment_update tells of

        async def sentiment_update(_product_id, data, _user_id):
            self.events.append(data["count"])

        monkeypatch.setattr(importlib.import_module("core.websocket"), "broadcast_sentiment_update", sentiment_update)

        # Everything that reads the time reads it from the clock.
        clock = self.clock

        class Now(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(1_800_000_000 + clock.time(), tz)

        analyzer = importlib.import_module("services.hybrid_sentiment_analyzer")
        monkeypatch.setattr(analyzer, "time", SimpleNamespace(monotonic=clock.time))
        monkeypatch.setattr(self.tasks, "_clock", clock.time, raising=False)
        for module in (analyzer, circuits, self.tasks):
            monkeypatch.setattr(module, "datetime", Now)
        self.spend = importlib.import_module("core.ai_spend")
        monkeypatch.setattr(self.spend, "time", SimpleNamespace(time=lambda: Now.now().timestamp()))
        importlib.import_module("core.rate_limit").limiter.reset()  # nothing is spent yet

    def start_process(self):
        """The worker process that the next runs are in: it remembers nothing of the providers."""
        self.circuits = self.circuits_module.RateLimitManager()
        self.monkeypatch.setattr(self.circuits_module, "_manager", self.circuits)

    def pass_time(self, seconds):
        self.clock.run_until_complete(asyncio.sleep(seconds))

    def provider(self, name, *answers):
        client = Provider(self, *answers)
        self.monkeypatch.setattr(self.ai, f"{name}_client", client)
        return client

    def add(self, count):
        """`count` new mentions, one minute after another: their names."""
        return self.add_posts(*[f"mention-{self.added + number:02}" for number in range(1, count + 1)])

    def add_posts(self, *names, **values):
        """A new mention for each name, which is its source_id too, one minute after another: the names."""
        with Session(self.database) as session:
            for name in names:
                self.added += 1
                session.add(
                    self.tables.SocialMention(
                        user_id=self.user,
                        product_id=self.product,
                        source="reddit",
                        source_id=name,
                        content=f"{name}: it broke in a day",
                        author="someone",
                        collected_at=datetime(2026, 12, 29, 9, tzinfo=UTC) + timedelta(minutes=self.added),
                        **values,
                    )
                )
            session.commit()
        return [*names]

    def delete(self, name):
        with Session(self.database) as session:
            session.execute(delete(self.tables.SocialMention).where(self.tables.SocialMention.source_id == name))
            session.commit()

    def refuse_the_scores_of(self, name):
        """The database does not take a row with them."""
        with self.database.begin() as connection:
            connection.execute(
                text(
                    f"CREATE TRIGGER refuse BEFORE INSERT ON sentiments WHEN NEW.raw_text LIKE '{name}%' "
                    "BEGIN SELECT RAISE(ABORT, 'refused'); END"
                )
            )

    async def wait(self, seconds):
        """What a request waits. The worker cancels the job at its soft time limit."""
        left = self.cut_off_at - self.clock.time()
        await asyncio.sleep(min(seconds, left))
        if seconds >= left:
            raise asyncio.CancelledError

    def run(self, batch_size=50, user_id=None):
        """One run: its result, with the `seconds` it took and its `progress`, the degraded mentions told
        of as each one began."""
        begun_at = self.clock.time()
        self.cut_off_at = begun_at + self.tasks.process_pending_mentions.soft_time_limit
        task = MagicMock()
        run = self.tasks._process_pending_mentions(task, batch_size, user_id)
        try:
            result = self.clock.run_until_complete(run)
        except asyncio.CancelledError:
            pytest.fail("the run was cut off at its time limit")
        told = [call.kwargs["meta"] for call in task.update_state.call_args_list]
        progress = [meta["degraded"] for meta in told if "current" in meta]
        return SimpleNamespace(**result, seconds=self.clock.time() - begun_at, progress=progress)

    def scored(self):
        """The mentions that are done, each with who scored it. Every one has its row of scores."""
        mention, sentiment = self.tables.SocialMention, self.tables.Sentiment
        with Session(self.database) as session:
            done = session.scalars(select(mention).where(mention.processed)).all()
            scores = {row.partition(":")[0] for row in session.scalars(select(sentiment.raw_text))}
            by = {
                row.source_id: row.raw_data["sentiment"]["sources_used"] for row in done if "sentiment" in row.raw_data
            }
        assert scores == set(by)
        return by

    def waiting(self):
        """The mentions that no run has touched, the oldest first."""
        mention = self.tables.SocialMention
        with Session(self.database) as session:
            rows = session.scalars(select(mention).where(~mention.processed).order_by(mention.collected_at)).all()
            assert all("sentiment" not in (row.raw_data or {}) for row in rows)
            return [row.source_id for row in rows]

    def circuit(self, name):
        circuit = self.circuits.get_circuit(name)
        return circuit.state.value, circuit.failure_count, circuit.last_failure_message

    def logged(self):
        return "\n".join(str(call.args[0]) for call in self.log.method_calls if call.args).lower()

    def warned(self):
        """The warnings since the last call: the job's, and those of the circuits."""
        warnings = [call.args[0] for call in self.log.warning.call_args_list]
        self.log.reset_mock()
        return warnings


@pytest.fixture
def job(tables, settings, tmp_path, monkeypatch):
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    job = Job(tables, settings, tmp_path / "mentions.db", monkeypatch)

    def opened(*_):
        job.open_connections += 1

    def closed(*_):
        job.open_connections -= 1

    def asked(_connection, _cursor, statement, parameters, _context, _executemany):
        job.statements.append((statement, parameters))

    listeners = [
        (NullPool, "checkout", opened),
        (NullPool, "checkin", closed),
        (Engine, "before_cursor_execute", asked),
    ]
    for listener in listeners:
        event.listen(*listener)
    yield job
    for listener in listeners:
        event.remove(*listener)
    job.clock.close()
    job.database.dispose()


def _refusal(status, *details):
    """What google-genai raises for this status."""
    errors = importlib.import_module("google.genai.errors")
    names = {429: "RESOURCE_EXHAUSTED", 500: "INTERNAL", 503: "UNAVAILABLE", 504: "DEADLINE_EXCEEDED"}
    body = {"error": {"code": status, "message": "THEIR-TEXT", "status": names[status], "details": [*details]}}
    return (errors.ClientError if status < 500 else errors.ServerError)(status, body)


def _used_up(quota, limit, wait):
    """Google's 429 for one of the key's limits."""
    violation = {"quotaMetric": "THEIR-TEXT", "quotaId": quota, "quotaValue": limit}
    return _refusal(
        429,
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [violation]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": wait},
    )


def _day_used_up():
    """What staging gets once its 20 requests a day are used."""
    return _used_up("GenerateRequestsPerDayPerProjectPerModel-FreeTier", "20", "27278s")


def _no_credit():
    """OpenAI's 429 for an account without credit."""
    http, openai = importlib.import_module("httpx2"), importlib.import_module("openai")
    answer = http.Response(429, request=http.Request("POST", "https://api.openai.com/v1/chat/completions"))
    code = "insufficient_quota"
    return openai.RateLimitError("THEIR-TEXT", response=answer, body={"type": code, "code": code})


# ---------------------------------------------------------------------------
# The made-up posts of an old version (BUG-1111)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("own", [False, True], ids=["for all", "for one merchant"])
def test_a_made_up_post_is_not_scored(job, own):
    """A database that still has them has millions, all older than the first real post."""
    made_up = job.add_posts("mock_serum_0", "mock_face cream_1", "mock_", raw_data={"mock": True})
    real = job.add_posts("mention-1", "mockingbird", "mock-up", "t3_mock_1", "t3_1kf7mock")

    result = job.run(batch_size=5, user_id=str(job.user) if own else None)

    assert (result.status, result.processed_count, result.error_count) == ("success", 5, 0)
    assert job.gemini.asked == real  # and none took the place of a real one
    assert set(job.scored()) == set(real)
    assert job.waiting() == made_up


def test_a_score_has_the_time_of_its_post(job):
    """By the time of the scoring, all posts of a product's first fetch were today's (BUG-739)."""
    job.add_posts("old", published_at=datetime(2026, 8, 1, 12, tzinfo=UTC))
    job.add_posts("undated")

    job.run()

    score = job.tables.Sentiment
    with Session(job.database) as session:
        times = {text.partition(":")[0]: at for text, at in session.execute(select(score.raw_text, score.published_at))}
    assert times["old"].replace(tzinfo=None) == datetime(2026, 8, 1, 12)
    assert times["undated"] is None


def test_the_real_posts_are_found_through_their_index(job):
    """PostgreSQL uses a partial index only for a query with the condition of the index."""
    [index] = job.tables.SocialMention.__table_args__

    job.run()

    [values] = [values for sql, values in job.statements if "source_id NOT LIKE ? ESCAPE '\\'" in sql]
    [pattern] = [value for value in values if "mock" in str(value)]
    assert index.dialect_options["postgresql"]["where"].text == f"source_id NOT LIKE '{pattern}'"


# ---------------------------------------------------------------------------
# The time of a run
# ---------------------------------------------------------------------------


def test_a_run_leaves_what_it_has_no_time_for_to_the_next_one(job):
    """Each answer comes a second before its limit."""
    mentions = job.add(12)
    job.gemini.answers = [24]

    result = job.run()

    assert (result.status, result.processed_count, result.left_for_next_run) == ("success", 9, 3)
    assert (result.error_count, result.degraded_count) == (0, 0)
    assert job.scored() == {name: ["vader", "gemini"] for name in mentions[:9]}
    assert job.events == [9]
    assert "3 mentions are left" in job.logged()

    newer = job.add(1)
    job.gemini.answers = [1]
    result = job.run()

    assert (result.processed_count, result.left_for_next_run) == (4, 0)
    assert job.gemini.asked == [*mentions, *newer]  # each once, and what was left first
    assert job.events == [9, 4]


def test_the_longest_run_ends_before_it_is_cut_off(job):
    """The ninth mention is begun just before the time is used, and then no provider answers."""
    mentions = job.add(10)
    job.gemini.answers = [*[24.9] * 8, NEVER]
    openai = job.provider("openai", NEVER)

    result = job.run()

    assert openai.asked == mentions[8:9]
    assert (result.status, result.processed_count, result.left_for_next_run) == ("success", 9, 1)
    assert job.events == [9]
    assert 240 < result.seconds < 255


# ---------------------------------------------------------------------------
# A provider that does not keep up
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("openai", [None, "without credit"])
@pytest.mark.parametrize("hiccup", [503, "slow"])
def test_one_slow_answer_costs_one_mention(job, hiccup, openai):
    """The provider was paused for a minute, and that is a batch: the word list scored all the others."""
    mentions = job.add(20)
    job.gemini.answers = [1, _refusal(503) if hiccup == 503 else 26, 1]
    if openai:
        openai = job.provider("openai", _no_credit())

    result = job.run()

    assert job.gemini.asked == mentions
    assert [name for name, by in job.scored().items() if "gemini" not in by] == mentions[1:2]
    assert (result.processed_count, result.degraded_count) == (20, 1)
    assert openai is None or openai.asked == mentions[1:2]
    assert job.circuit("gemini") == ("closed", 0, "")


def test_one_bad_answer_of_openai_costs_one_mention(job):
    """While Gemini was paused, one error of OpenAI's gave the rest of the batch to the word list."""
    mentions = job.add(20)
    job.gemini.answers = [_refusal(503)]
    openai = job.provider("openai", 1, 1, 1, _refusal(500), 1)

    result = job.run()

    assert (job.gemini.asked, openai.asked) == (mentions[:2], mentions)
    assert [name for name, by in job.scored().items() if "openai" not in by] == mentions[3:4]
    assert (result.processed_count, result.degraded_count) == (20, 1)


@pytest.mark.parametrize(("status", "seconds"), [(None, 55), (503, 5), (504, 5)], ids=["silent", "503", "504"])
def test_openai_scores_the_batch_when_gemini_does_not_keep_up(job, status, seconds):
    mentions = job.add(5)
    job.gemini.answers = [_refusal(status) if status else NEVER]
    openai = job.provider("openai", 1)

    result = job.run()

    assert result.seconds == pytest.approx(seconds)  # Gemini's 25 seconds twice, not for each mention
    assert (job.gemini.asked, openai.asked) == (mentions[:2], mentions)
    assert job.scored() == {name: ["vader", "openai"] for name in mentions}
    assert result.degraded_count == 0
    assert job.circuit("gemini") == ("closed", 1, DOES_NOT_KEEP_UP)
    assert "gemini does not keep up" in job.logged()
    assert "rate limit" not in job.logged()


@pytest.mark.parametrize("openai", [None, "without credit"])
def test_vader_scores_the_batch_when_there_is_no_other_provider(job, openai):
    """As after a rate limit. The circuit opens the second time in a row, and says why."""
    mentions = job.add(7)
    job.gemini.answers = [NEVER]
    if openai:
        openai = job.provider("openai", _no_credit())

    result = job.run(batch_size=5)

    assert result.seconds == pytest.approx(50)
    assert job.scored() == {name: ["vader"] for name in mentions[:5]}
    assert (result.processed_count, result.left_for_next_run, result.degraded_count) == (5, 0, 5)
    assert job.circuit("gemini") == ("closed", 1, DOES_NOT_KEEP_UP)

    result = job.run()

    assert job.gemini.asked == [*mentions[:2], *mentions[5:]]
    assert openai is None or openai.asked == mentions[:1]
    assert job.circuit("gemini") == ("open", 2, DOES_NOT_KEEP_UP)
    assert "rate limit" not in job.logged()


@pytest.mark.parametrize("openai", [True, False], ids=["with openai", "without"])
def test_a_rate_limit_is_recorded_as_one(job, openai):
    job.add(2)
    job.gemini.answers = [_refusal(429)]
    if openai:
        job.provider("openai", 1)

    job.run()

    assert job.circuit("gemini") == ("open", 1, "Rate limit (429)")
    assert "rate limit" in job.logged()
    assert "keep up" not in job.logged()


# ---------------------------------------------------------------------------
# A provider whose limit is reached
# ---------------------------------------------------------------------------


def test_both_are_left_alone_for_an_hour(job):
    """As on staging on 2026-12-29. Google says to come back in 27,278 seconds: until then every run asked
    both again. An hour later one request tries, in case the owner has switched billing on."""
    mentions = job.add(3)
    job.gemini.answers = [_day_used_up(), 1]
    openai = job.provider("openai", _no_credit())

    result = job.run()

    assert (job.gemini.asked, openai.asked) == (mentions[:1], mentions[:1])
    assert job.scored() == {name: ["vader"] for name in mentions}
    assert (result.degraded_count, result.progress) == (3, [0, 1, 2])
    assert "processed 3 mentions (3 degraded/vader-only)" in job.logged()
    assert "their-text" not in job.logged()
    assert job.warned() == [
        f"Circuit gemini → OPEN for 3600s. Reason: {DAY_IS_OVER}",
        f"Circuit openai → OPEN for 3600s. Reason: {NO_CREDIT}",
    ]

    for minutes in range(5, 60, 5):
        job.pass_time(300)
        job.add(1)
        assert job.run().degraded_count == 1
        left = 3600 - 60 * minutes
        assert job.warned() == [
            f"Circuit gemini is OPEN for {left} s more: {DAY_IS_OVER}",
            f"Circuit openai is OPEN for {left} s more: {NO_CREDIT}",
        ]
    assert (job.gemini.asked, openai.asked) == (mentions[:1], mentions[:1])

    job.pass_time(300)
    [newest] = job.add(1)
    assert job.run().degraded_count == 0
    assert (job.gemini.asked, openai.asked) == ([mentions[0], newest], mentions[:1])
    assert job.circuit("gemini") == ("closed", 0, "")
    assert job.warned() == []

    # The hour is over for good: the next limit has its own length.
    job.gemini.answers = [_refusal(429)]
    job.add(1)
    job.run()
    assert "Circuit gemini → OPEN for 60s. Reason: Rate limit (429)" in job.warned()


def test_gemini_answers_the_next_one_when_openai_has_no_credit(job):
    """One request of Gemini's failed, and the word list scored the other 49 mentions of the batch."""
    mentions = job.add(4)
    job.gemini.answers = [_refusal(500), 1]
    openai = job.provider("openai", _no_credit())

    result = job.run()

    assert (job.gemini.asked, openai.asked) == (mentions, mentions[:1])
    assert job.scored() == {mentions[0]: ["vader"], **{name: ["vader", "gemini"] for name in mentions[1:]}}
    assert (result.degraded_count, result.progress) == (1, [0, 1, 1, 1])
    assert job.circuit("gemini") == ("closed", 0, "")
    assert job.circuit("openai") == ("open", 1, NO_CREDIT)


def test_openai_scores_while_gemini_is_left_alone(job):
    """In the next runs of this process too. Another one asks Gemini for itself, once."""
    mentions = job.add(2)
    job.gemini.answers = [_day_used_up()]
    openai = job.provider("openai", 1)

    for _ in range(2):
        assert job.run().degraded_count == 0
        mentions += job.add(2)
    assert (job.gemini.asked, openai.asked) == (mentions[:1], mentions[:4])
    assert job.circuit("gemini") == ("open", 1, DAY_IS_OVER)

    job.start_process()
    assert job.run().degraded_count == 0
    assert (job.gemini.asked, openai.asked) == ([mentions[0], mentions[4]], mentions)


def test_a_limit_that_ends_within_the_run(job):
    """OpenAI needs a second for each mention, and Gemini may be asked again after three."""
    mentions = job.add(5)
    job.gemini.answers = [_used_up("GenerateRequestsPerMinutePerProjectPerModel-FreeTier", "10", "2.5s"), 1]
    openai = job.provider("openai", 1)

    result = job.run()

    assert (openai.asked, job.gemini.asked) == (mentions[:3], [mentions[0], *mentions[3:]])
    assert result.degraded_count == 0
    assert job.circuit("gemini") == ("closed", 0, "")
    assert job.warned() == []


def test_a_batch_begins_with_what_the_circuits_remember(job):
    """Gemini's is open and OpenAI's half open: Gemini was asked all the same."""
    job.circuits.record_rate_limit("gemini", 3600)
    job.circuits.record_rate_limit("openai", 60)
    job.pass_time(100)
    mentions = job.add(2)
    openai = job.provider("openai", 1)

    job.run()

    assert (job.gemini.asked, openai.asked) == ([], mentions)
    assert job.circuit("openai") == ("closed", 0, "")
    assert job.circuits.get_circuit("gemini").seconds_left() == 3600 - 100 - 2


@pytest.mark.parametrize(
    ("overloaded", "said"),
    [(False, "OpenAI rate limited too (retry after 3600s)"), (True, "OpenAI did not answer in time either")],
    ids=["a rate limit", "an overload"],
)
def test_a_pause_of_an_earlier_run_is_told_as_what_it_was(job, caplog, overloaded, said):
    if overloaded:
        for _ in range(2):
            job.circuits.record_failure("openai", DOES_NOT_KEEP_UP)
    else:
        job.circuits.record_rate_limit("openai", 3600)
    job.gemini.answers = [_refusal(429)]
    job.provider("openai", 1)
    job.add(1)

    with caplog.at_level("WARNING"):
        job.run()

    assert said in caplog.text


# ---------------------------------------------------------------------------
# What the answers may cost (BUG-709)
# ---------------------------------------------------------------------------


def test_three_quarters_of_the_days_total_are_left_for_the_merchants(job):
    """When the first is spent, the word list scores the rest of the batch and the next ones, until midnight UTC."""
    job.monkeypatch.setattr(job.spend, "DOLLARS_PER_DAY", 0.04)  # a quarter of it is three answers and a third
    mentions = job.add(6)
    openai = job.provider("openai", 1)
    assert job.run().degraded_count == 2
    del mentions[4:]

    job.add(3)
    result = job.run()

    assert (result.processed_count, result.degraded_count, result.error_count) == (3, 3, 0)
    assert "a quarter of the day's total for ai is spent" in job.logged()
    assert job.warned() == []
    assert job.circuit("gemini") == job.circuit("openai") == ("closed", 0, "")

    job.pass_time(job.spend.seconds_left_today())
    mentions += job.add(2)
    assert job.run().degraded_count == 0
    assert (job.gemini.asked, openai.asked) == (mentions, [])


def test_a_day_that_is_spent_during_a_run(job):
    """
    By the merchants' pages, right after the job looked what is left. The word list scores the mentions, and no
    provider is to blame.
    """
    job.monkeypatch.setattr(job.spend, "background_ai_spend_left", lambda: True)
    mentions = job.add(4)
    openai = job.provider("openai", 1)
    job.gemini.on_request = lambda name: job.spend.count_ai_spend(8_000_000) if name == mentions[1] else None

    result = job.run()

    assert (job.gemini.asked, openai.asked) == (mentions[:2], [])
    assert (result.processed_count, result.degraded_count, result.error_count) == (4, 2, 0)
    assert job.warned() == []
    assert job.circuit("gemini") == job.circuit("openai") == ("closed", 0, "")


# ---------------------------------------------------------------------------
# The database meanwhile
# ---------------------------------------------------------------------------


def test_no_connection_is_open_while_a_model_works(job):
    """Nor for the mention after one whose scores the database refused: that one is read again."""
    mentions = job.add(3)
    job.refuse_the_scores_of(mentions[0])

    result = job.run()

    assert set(job.scored()) == set(mentions[1:])
    assert (result.processed_count, result.error_count) == (2, 1)
    assert job.connections_at_requests == [0, 0, 0]


def test_a_mention_deleted_while_a_model_works_leaves_nothing(job):
    mentions = job.add(3)
    job.gemini.on_request = lambda name: job.delete(name) if name == mentions[1] else None

    result = job.run()

    assert set(job.scored()) == {mentions[0], mentions[2]}
    assert (result.processed_count, result.error_count) == (2, 1)
    assert job.events == [2]


def test_a_mention_that_was_not_stored_is_not_counted_as_degraded(job):
    """Gemini fails, the word list scores the mention, and it is gone."""
    mentions = job.add(2)
    job.gemini.answers = [RuntimeError(), 1]
    job.gemini.on_request = lambda name: job.delete(name) if name == mentions[0] else None

    result = job.run()

    assert (result.processed_count, result.degraded_count, result.error_count) == (1, 0, 1)


def test_a_mention_deleted_before_its_turn_is_skipped(job):
    """It is missed when it is read again, after an earlier mention's error."""
    mentions = job.add(3)
    job.refuse_the_scores_of(mentions[0])
    job.gemini.on_request = lambda name: job.delete(mentions[1])

    result = job.run()

    assert job.gemini.asked == [mentions[0], mentions[2]]
    assert (result.processed_count, result.error_count) == (1, 1)
