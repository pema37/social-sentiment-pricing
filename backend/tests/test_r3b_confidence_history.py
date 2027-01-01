"""
BUG-325 / audit-r2-4 (fixed 2026-12-16): the confidence calculator reads the database.

Until 2026-12-16 RecommendationService built ConfidenceCalculator() without a session and called
it without the merchant's or the product's id, so two of the five components of every confidence
score were the constant 0.5 (historical accuracy, market stability). A third was constant too
(review E-M1): signal agreement counted only {"contribution_percent": n} entries, a shape
production never builds (SignalProcessor.calculate_price_impact returns one signed number per
signal). Nothing fed the rule "high volatility: manual review".

These tests run ConfidenceCalculator on a real AsyncSession (in-memory SQLite through aiosqlite)
holding the rows it reads: price_history, sentiments and recommendation_outcomes. They pin:

  * evaluate() computes every component once, in three SELECTs, and returns both confidences:
    `snapshot`, computed as before 2026-12-16, and `history`, the session-backed one;
  * CONFIDENCE_HISTORY_MODE: in "shadow" (the default, and what any other value means) the
    confidence in force is the snapshot's, whatever the database holds; in "live" it is the
    session-backed one. calculate() and get_confidence_breakdown() return the one in force;
  * missing data is neutral: no price and no sentiment history leaves market stability at 0.5,
    as before; one side alone counts at full weight; nothing is assumed stable;
  * the price history is read for the merchant and the product, within its 14 days, the
    sentiment within its 7; historical accuracy within the merchant, the rule type and 90 days;
  * the high-volatility reading (the combined volatility, or the price's own, at 15 % or more)
    and its factors["manual_review_required"] marker;
  * signal agreement, session-backed, on the impacts as SignalProcessor builds them;
  * a failed read is raised, not swallowed: the caller's SAVEPOINT depends on it.

The confidence a recommendation is given, and what it decides, is pinned in
tests/test_r3b_confidence_generation.py.
"""

from __future__ import annotations

import importlib
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import DateTime, event, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import PriceRecommendation
from models.pricing_rule import PricingRule
from models.product import Product
from models.recommendation_outcome import OutcomeLabel, RecommendationOutcome
from models.sentiment import Sentiment
from models.social_mention import SocialMention
from models.user import User

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

TABLES = [
    model.__table__
    for model in (
        User,
        Product,
        PricingRule,
        PriceRecommendation,
        PriceHistory,
        Sentiment,
        SocialMention,
        RecommendationOutcome,
    )
]

NEUTRAL = Decimal("0.5")


# ---------------------------------------------------------------------------
# SQLite stand-ins for what the models get from Postgres (as in tests/test_price_apply_guards.py)
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


class _TimestampTZ(SQLITE_DATETIME):
    """DateTime(timezone=True) as Postgres timestamptz behaves: stored in UTC, read back aware."""

    def bind_processor(self, dialect):
        process = super().bind_processor(dialect)

        def to_utc(value):
            if isinstance(value, datetime) and value.tzinfo is not None:
                value = value.astimezone(UTC)
            return process(value)

        return to_utc if self.timezone else process

    def result_processor(self, dialect, coltype):
        process = super().result_processor(dialect, coltype)

        def as_utc(value):
            value = process(value)
            return value if value is None else value.replace(tzinfo=UTC)

        return as_utc if self.timezone else process


# ---------------------------------------------------------------------------
# The services, freshly imported on the real settings
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: everything is loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: everything is loaded on the real core.logging."""


# Everything first-party except models.*: a SQLModel table can be defined only once per process.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module")
def app():
    """The pricing services on freshly imported modules (other test files' copies may hold
    their stand-ins); the copies that were loaded before are put back afterwards."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        yield SimpleNamespace(
            confidence=importlib.import_module("services.pricing.confidence_calculator"),
            MarketSignals=importlib.import_module("services.pricing.rule_evaluator").MarketSignals,
            SignalProcessor=importlib.import_module("services.pricing.signal_processor").SignalProcessor,
        )
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


@pytest.fixture
def live(app, monkeypatch):
    """CONFIDENCE_HISTORY_MODE = "live" for this test."""
    monkeypatch.setattr(app.confidence, "CONFIDENCE_HISTORY_MODE", "live", raising=False)


# ---------------------------------------------------------------------------
# The database
# ---------------------------------------------------------------------------


class Database:
    def __init__(self, engine):
        self.sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        self.statements: list[str] = []
        self.user_id = uuid4()
        self.product_id = uuid4()

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def _record(conn, cursor, statement, parameters, context, executemany):
            self.statements.append(statement)

    def selects(self) -> list[str]:
        return [statement for statement in self.statements if statement.lstrip().upper().startswith("SELECT")]

    async def add(self, *rows) -> None:
        async with self.sessions() as db:
            for row in rows:
                db.add(row)
                await db.flush()
            await db.commit()

    async def price_changes(self, *changes, user_id: UUID | None = None, product_id: UUID | None = None) -> None:
        """PriceHistory rows: (new price, days ago) each."""
        now = datetime.now(UTC)
        await self.add(
            *(
                PriceHistory(
                    user_id=user_id or self.user_id,
                    product_id=product_id or self.product_id,
                    old_price=Decimal("50.00"),
                    new_price=Decimal(new_price),
                    change_percent=Decimal("0.00"),
                    change_reason=ChangeReason.MANUAL.value,
                    created_at=now - timedelta(days=days_ago, minutes=number),
                )
                for number, (new_price, days_ago) in enumerate(changes)
            )
        )

    async def sentiments(self, *posts, product_id: UUID | None = None) -> None:
        """Sentiment rows: (compound score, days ago) each."""
        now = datetime.now(UTC)
        await self.add(
            *(
                Sentiment(
                    product_id=product_id or self.product_id,
                    source="reddit",
                    raw_text="post",
                    compound_score=Decimal(score),
                    positive_score=Decimal("0.300"),
                    negative_score=Decimal("0.100"),
                    neutral_score=Decimal("0.600"),
                    analyzed_at=now - timedelta(days=days_ago, minutes=number),
                )
                for number, (score, days_ago) in enumerate(posts)
            )
        )

    async def outcomes(
        self, *labels: OutcomeLabel, rule_type: str = "time_based", user_id: UUID | None = None, days_ago: int = 3
    ) -> None:
        """RecommendationOutcome rows of the merchant, one per label."""
        moment = datetime.now(UTC) - timedelta(days=days_ago)
        await self.add(
            *(
                RecommendationOutcome(
                    user_id=user_id or self.user_id,
                    recommendation_id=uuid4(),
                    product_id=self.product_id,
                    rule_type=rule_type,
                    price_before=Decimal("50.00"),
                    price_after=Decimal("49.00"),
                    price_change_percent=Decimal("-2.00"),
                    original_confidence=Decimal("0.70"),
                    outcome_label=label,
                    price_applied_at=moment,
                    measured_at=moment,
                    created_at=moment,
                )
                for label in labels
            )
        )


@pytest_asyncio.fixture
async def database():
    """A fresh in-memory database per test: one merchant and one product, no history."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    database = Database(engine)
    now = datetime.now(UTC)
    await database.add(
        User(id=database.user_id, email="owner@example.com", username="owner", hashed_password="x", is_active=True),
        Product(
            id=database.product_id,
            user_id=database.user_id,
            name="Serum",
            sku="SKU-1",
            current_price=Decimal("50.00"),
            created_at=now,
            updated_at=now,
        ),
    )
    yield database
    await engine.dispose()


async def evaluate(app, database, signals=None, price_impacts=None, rule_type="time_based", **ids):
    """ConfidenceCalculator.evaluate() for the merchant's product, in a session of its own."""
    ids.setdefault("user_id", database.user_id)
    ids.setdefault("product_id", database.product_id)
    async with database.sessions() as db:
        calculator = app.confidence.ConfidenceCalculator(db)
        return await calculator.evaluate(signals or app.MarketSignals(), price_impacts or {}, rule_type, **ids)


# 3 price changes within 14 days: 50.00, 50.50, 51.00 (coefficient of variation 0.01).
STEADY_PRICES = (("50.00", 6), ("50.50", 4), ("51.00", 2))
# 40.00, 50.00, 60.00: a coefficient of variation of 0.16, over the 15 % threshold.
SWINGING_PRICES = (("40.00", 6), ("50.00", 4), ("60.00", 2))
# 45.00, 50.00, 55.00: 0.08, between the thresholds.
MOVING_PRICES = (("45.00", 6), ("50.00", 4), ("55.00", 2))
# 5 analysed posts within 7 days, standard deviation 0.03: sentiment volatility 0.02.
CALM_POSTS = (("0.500", 5), ("0.550", 4), ("0.450", 3), ("0.520", 2), ("0.480", 1))
# Standard deviation 0.72: sentiment volatility 0.36.
SWINGING_POSTS = (("-0.800", 5), ("0.800", 4), ("-0.800", 3), ("0.800", 2), ("0.000", 1))


# ---------------------------------------------------------------------------
# No history: the confidence of today
# ---------------------------------------------------------------------------


def _signals(app, competitors: int = 0, **values):
    """MarketSignals with `competitors` competitor prices."""
    return app.MarketSignals(
        competitor_prices={uuid4(): Decimal("48.00") + number for number in range(competitors)}, **values
    )


TODAY = [
    # (rule type, signals, the confidence before 2026-12-16)
    pytest.param("competitor_relative", {"competitors": 2}, "0.49", id="competitor rule, 2 competitors"),
    pytest.param("competitor_relative", {"competitors": 3}, "0.52", id="competitor rule, 3 competitors"),
    pytest.param(
        "sentiment_threshold",
        {
            "sentiment_score": Decimal("0.8"),
            "sentiment_change_24h": Decimal("0.1"),
            "mention_count_24h": 30,
            "competitors": 1,
        },
        "0.59",
        id="sentiment rule, 30 mentions, 1 competitor",
    ),
    pytest.param("time_based", {}, "0.45", id="time rule, no data"),
]


@pytest.mark.parametrize(("rule_type", "values", "today"), TODAY)
async def test_without_history_the_session_backed_confidence_is_todays(app, database, rule_type, values, today):
    """Missing data is neutral: a merchant without outcomes and a product without price or
    sentiment history get 0.5 for both components, with a session as without one."""
    signals = _signals(app, **values)
    price_impacts = app.SignalProcessor(None).calculate_price_impact(signals, None)

    result = await evaluate(app, database, signals, price_impacts, rule_type)

    assert result.volatility == app.confidence.Volatility(price=None, sentiment=None)
    assert (result.history.historical_accuracy, result.history.market_stability) == (NEUTRAL, NEUTRAL)
    assert result.history.overall == Decimal(today)
    assert result.overall == Decimal(today)
    assert result.high_volatility is False
    assert result.manual_review() is None


# ---------------------------------------------------------------------------
# Market stability and the high-volatility reading
# ---------------------------------------------------------------------------


async def test_a_steady_history_lifts_the_session_backed_confidence_only(app, database):
    await database.price_changes(*STEADY_PRICES)
    await database.sentiments(*CALM_POSTS)

    result = await evaluate(app, database)

    assert result.volatility == app.confidence.Volatility(price=Decimal("0.01"), sentiment=Decimal("0.02"))
    assert result.history.market_stability == Decimal("1.0")
    # 0.20 x (1.0 - 0.5): the session-backed confidence is a tenth higher ...
    assert result.history.overall == Decimal("0.55")
    # ... and the one in force (shadow mode) is the one of before: time rule, no data.
    assert (result.mode, result.overall, result.snapshot.overall) == ("shadow", Decimal("0.45"), Decimal("0.45"))
    assert result.manual_review() is None


async def test_a_volatile_price_history_is_a_high_volatility_reading(app, database):
    await database.price_changes(*SWINGING_PRICES)

    result = await evaluate(app, database)

    assert result.volatility == app.confidence.Volatility(price=Decimal("0.16"), sentiment=None)
    assert result.volatility.combined == Decimal("0.16")
    assert result.history.market_stability == Decimal("0.3")
    assert result.high_volatility is True
    assert result.manual_review() == {"source": "market_volatility", "combined": 0.16, "threshold": 0.15}
    # Active in shadow mode too, where the confidence in force does not move.
    assert (result.mode, result.overall) == ("shadow", Decimal("0.45"))
    assert result.history.overall == Decimal("0.41")


@pytest.mark.parametrize(
    ("prices", "posts", "volatility", "stability", "high"),
    [
        pytest.param((), SWINGING_POSTS, (None, "0.36"), "0.3", True, id="sentiment alone, swinging"),
        pytest.param((), CALM_POSTS, (None, "0.02"), "1.0", False, id="sentiment alone, calm"),
        # 1.0 - 0.7 x (0.08 - 0.05) / 0.10. Assumed stable, the missing side made this 0.87.
        pytest.param(MOVING_PRICES, (), ("0.08", None), "0.79", False, id="prices alone, moving"),
        pytest.param(STEADY_PRICES, (), ("0.01", None), "1.0", False, id="prices alone, steady"),
        # Two price changes and four posts measure nothing.
        pytest.param(SWINGING_PRICES[:2], SWINGING_POSTS[:4], (None, None), "0.5", False, id="too few samples"),
    ],
)
async def test_one_side_alone_counts_at_full_weight(app, database, prices, posts, volatility, stability, high):
    await database.price_changes(*prices)
    await database.sentiments(*posts)

    result = await evaluate(app, database)

    price, sentiment = (None if value is None else Decimal(value) for value in volatility)
    assert result.volatility == app.confidence.Volatility(price=price, sentiment=sentiment)
    assert result.volatility.combined == (price if sentiment is None else sentiment)
    assert result.history.market_stability == Decimal(stability)
    assert result.high_volatility is high
    if high:
        assert result.manual_review() == {
            "source": "market_volatility",
            "combined": float(result.volatility.combined),
            "threshold": 0.15,
        }


async def test_a_volatile_price_is_flagged_even_when_calm_sentiment_dilutes_the_combined_figure(app, database):
    """ApprovalService's automatic checks refuse a product whose own price is volatile (round 2b,
    pricing-r3-5). The reading taken when a recommendation is generated agrees with them."""
    await database.price_changes(*SWINGING_PRICES)
    await database.sentiments(*CALM_POSTS)

    result = await evaluate(app, database)

    # 0.6 x 0.16 + 0.4 x 0.02: under the threshold; the price alone is over it.
    assert result.volatility.combined == Decimal("0.104")
    assert result.history.market_stability == Decimal("0.62")
    assert result.high_volatility is True
    assert result.manual_review() == {"source": "price_volatility", "price": 0.16, "threshold": 0.15}


async def test_rows_outside_the_windows_are_not_samples(app, database):
    """Prices count for 14 days, posts for 7."""
    await database.price_changes(("40.00", 25), ("50.00", 20), ("60.00", 15))
    await database.sentiments(*((score, 8) for score, _ in SWINGING_POSTS))

    result = await evaluate(app, database)

    assert result.volatility == app.confidence.Volatility(price=None, sentiment=None)
    assert result.history.market_stability == NEUTRAL
    assert result.manual_review() is None


async def test_only_the_merchants_own_history_of_the_product_is_read(app, database):
    """PriceHistory is read for the merchant and the product (tenant isolation, defence in depth)."""
    another_merchant, another_product = uuid4(), uuid4()
    await database.price_changes(*SWINGING_PRICES, user_id=another_merchant)
    await database.price_changes(*SWINGING_PRICES, product_id=another_product)
    await database.sentiments(*SWINGING_POSTS, product_id=another_product)

    result = await evaluate(app, database)
    theirs = await evaluate(app, database, user_id=another_merchant)

    assert result.volatility == app.confidence.Volatility(price=None, sentiment=None)
    assert result.manual_review() is None
    assert theirs.volatility == app.confidence.Volatility(price=Decimal("0.16"), sentiment=None)


# ---------------------------------------------------------------------------
# Historical accuracy
# ---------------------------------------------------------------------------

POSITIVE, NEGATIVE, NEUTRAL_LABEL, INCONCLUSIVE = (
    OutcomeLabel.POSITIVE,
    OutcomeLabel.NEGATIVE,
    OutcomeLabel.NEUTRAL,
    OutcomeLabel.INCONCLUSIVE,
)


async def test_historical_accuracy_is_the_positive_share_of_the_merchants_labelled_outcomes(app, database):
    await database.outcomes(POSITIVE, POSITIVE, POSITIVE, POSITIVE, NEGATIVE)

    result = await evaluate(app, database)

    assert result.history.historical_accuracy == Decimal("0.80")
    # 0.15 x (0.80 - 0.5) = 0.045 more, session-backed only: 0.495, stored as 0.50.
    assert result.history.overall == Decimal("0.50")
    assert (result.overall, result.snapshot.historical_accuracy) == (Decimal("0.45"), NEUTRAL)


async def test_historical_accuracy_needs_five_labelled_outcomes_of_the_rule_type_in_90_days(app, database):
    await database.outcomes(POSITIVE, POSITIVE, POSITIVE, POSITIVE)  # four only
    await database.outcomes(INCONCLUSIVE, INCONCLUSIVE, INCONCLUSIVE)  # not labelled
    await database.outcomes(POSITIVE, POSITIVE, POSITIVE, user_id=uuid4())  # another merchant's
    await database.outcomes(POSITIVE, POSITIVE, POSITIVE, rule_type="volume_surge")  # another rule type
    await database.outcomes(POSITIVE, POSITIVE, POSITIVE, days_ago=91)  # too old

    result = await evaluate(app, database)

    assert result.history.historical_accuracy == NEUTRAL

    await database.outcomes(NEUTRAL_LABEL)  # the fifth: 4 of 5 positive
    assert (await evaluate(app, database)).history.historical_accuracy == Decimal("0.80")


# ---------------------------------------------------------------------------
# One evaluation, three reads
# ---------------------------------------------------------------------------


async def test_evaluate_reads_each_table_once(app, database):
    """It computed the breakdown by running calculate() again, and each volatility twice more."""
    await database.price_changes(*STEADY_PRICES)
    await database.sentiments(*CALM_POSTS)
    await database.outcomes(POSITIVE, POSITIVE, POSITIVE, POSITIVE, NEGATIVE)
    database.statements.clear()

    result = await evaluate(app, database)

    selects = database.selects()
    assert len(selects) == 3, selects
    for table in ("price_history", "sentiments", "recommendation_outcomes"):
        assert sum(f"FROM {table}" in statement for statement in selects) == 1, selects
    assert result.history.overall == Decimal("0.60")  # 0.45 + 0.10 (stability) + 0.045 (accuracy)


def _fetched(statement: str) -> list[str]:
    """The columns a SELECT statement fetches."""
    columns = statement.split("FROM", 1)[0].strip()[len("SELECT") :]
    return [column.strip() for column in columns.split(",")]


async def test_the_volatility_reads_fetch_only_the_figures_they_use(app, database):
    """Every generation runs them, the rule path's and the competitor fallback's: the prices and
    the posts' scores are fetched, not whole rows (up to 100 posts, each with its text)."""
    await database.price_changes(*STEADY_PRICES)
    await database.sentiments(*CALM_POSTS)
    database.statements.clear()

    result = await evaluate(app, database, rule_type=None)

    (prices,) = [statement for statement in database.selects() if "FROM price_history" in statement]
    (posts,) = [statement for statement in database.selects() if "FROM sentiments" in statement]
    assert _fetched(prices) == ["price_history.new_price"]
    assert _fetched(posts) == ["sentiments.compound_score"]
    assert result.volatility == app.confidence.Volatility(price=Decimal("0.01"), sentiment=Decimal("0.02"))


async def test_without_a_session_or_ids_nothing_is_read(app, database):
    database.statements.clear()

    async with database.sessions() as db:
        no_ids = await app.confidence.ConfidenceCalculator(db).evaluate(app.MarketSignals(), {}, "time_based")
    no_session = await app.confidence.ConfidenceCalculator().evaluate(
        app.MarketSignals(), {}, "time_based", user_id=database.user_id, product_id=database.product_id
    )

    assert database.selects() == []
    for result in (no_ids, no_session):
        assert result.volatility == app.confidence.Volatility(price=None, sentiment=None)
        assert result.history == result.snapshot
        assert result.overall == Decimal("0.45")


# ---------------------------------------------------------------------------
# Signal agreement on the impacts SignalProcessor builds (review E-M1)
# ---------------------------------------------------------------------------

UP, DOWN = Decimal("0.6"), Decimal("-0.6")  # sentiment scores: an impact of +3.0 and of -3.0
MORE, FEWER = {"mention_count_24h": 120, "mention_baseline": 60}, {"mention_count_24h": 30, "mention_baseline": 60}
VIRAL = {"viral_detected": True}
TRENDING = {"is_trending": True, "trend_strength": Decimal("0.9")}

AGREEMENT = [
    # (signals, the impacts SignalProcessor builds from them, session-backed signal agreement)
    pytest.param({}, {}, "0.5", id="no signal"),
    pytest.param({"sentiment_score": UP}, {"sentiment": 3.0}, "0.5", id="one signal agrees with nothing"),
    pytest.param({"sentiment_score": UP, **MORE}, {"sentiment": 3.0, "volume": 5.0}, "1.0", id="two signals, both up"),
    pytest.param(
        {"sentiment_score": DOWN, **FEWER}, {"sentiment": -3.0, "volume": -2.5}, "1.0", id="two signals, both down"
    ),
    pytest.param(
        {"sentiment_score": DOWN, **MORE}, {"sentiment": -3.0, "volume": 5.0}, "0.3", id="two signals, opposed"
    ),
    pytest.param(
        {"sentiment_score": UP, **MORE, **VIRAL, **TRENDING},
        {"sentiment": 3.0, "volume": 5.0, "viral": 5.0, "trend": 2.7},
        "1.0",
        id="four signals, all up",
    ),
    pytest.param(
        {"sentiment_score": DOWN, **MORE, **VIRAL, **TRENDING},
        {"sentiment": -3.0, "volume": 5.0, "viral": 5.0, "trend": 2.7},
        "0.8",
        id="three of four",
    ),
    pytest.param(
        {"sentiment_score": DOWN, **FEWER, **VIRAL},
        {"sentiment": -3.0, "volume": -2.5, "viral": 5.0},
        "0.6",
        id="two of three",
    ),
    pytest.param(
        {"sentiment_score": DOWN, **FEWER, **VIRAL, **TRENDING},
        {"sentiment": -3.0, "volume": -2.5, "viral": 5.0, "trend": 2.7},
        "0.3",
        id="two against two",
    ),
    pytest.param(
        {"sentiment_score": UP, "mention_count_24h": 60, "mention_baseline": 60},
        {"sentiment": 3.0, "volume": 0.0},
        "0.5",
        id="an impact of zero points nowhere",
    ),
]


@pytest.mark.parametrize(("values", "impacts", "agreement"), AGREEMENT)
async def test_signal_agreement_reads_the_impacts_the_signal_processor_builds(
    app, database, values, impacts, agreement
):
    signals = app.MarketSignals(**values)
    price_impacts = app.SignalProcessor(None).calculate_price_impact(signals, None)
    assert price_impacts == pytest.approx(impacts)  # the shapes production builds: flat numbers

    result = await evaluate(app, database, signals, price_impacts)

    assert result.history.signal_agreement == Decimal(agreement)
    # The confidence in force (shadow mode) keeps the component it always had on these shapes.
    assert result.snapshot.signal_agreement == NEUTRAL
    assert result.overall == result.snapshot.overall


async def test_the_confidence_in_force_keeps_the_old_reading_of_contribution_dicts(app, database):
    """The shape the unit tests fed (production never builds it) scores as it did, in the
    snapshot; the session-backed component reads a number wherever it finds one."""
    impacts = {
        "sentiment": {"contribution_percent": 3.0},
        "competitor": {"contribution_percent": -2.0},
        "total_contribution_percent": 1.0,
    }

    result = await evaluate(app, database, price_impacts=impacts)

    assert result.snapshot.signal_agreement == Decimal("0.6")  # one against one scored above neutral
    assert result.history.signal_agreement == Decimal("0.3")


# ---------------------------------------------------------------------------
# CONFIDENCE_HISTORY_MODE
# ---------------------------------------------------------------------------

RICH = {
    "sentiment_score": Decimal("0.8"),
    "sentiment_change_24h": Decimal("0.1"),
    "mention_count_24h": 120,
    "mention_baseline": 60,
    "competitors": 3,
}


def test_the_mode_is_shadow_until_the_owner_switches_it(app):
    assert app.confidence.CONFIDENCE_HISTORY_MODE == "shadow"


async def test_in_shadow_mode_the_session_backed_confidence_is_reported_beside_the_one_in_force(app, database):
    await database.price_changes(*STEADY_PRICES)
    await database.sentiments(*CALM_POSTS)
    await database.outcomes(POSITIVE, POSITIVE, POSITIVE, POSITIVE, NEGATIVE)
    signals = _signals(app, **RICH)
    price_impacts = app.SignalProcessor(None).calculate_price_impact(signals, None)

    result = await evaluate(app, database, signals, price_impacts)

    assert (result.mode, result.overall) == ("shadow", Decimal("0.70"))
    # The breakdown of the confidence in force, exactly as it was stored before.
    assert result.breakdown() == {
        "overall": 0.70,
        "components": {
            "data_quality": {
                "score": 1.0,
                "weight": 0.25,
                "factors": {"mention_count_24h": 120, "has_sentiment": True, "competitor_count": 3},
            },
            "signal_agreement": {"score": 0.5, "weight": 0.25},
            "rule_confidence": {"score": 1.0, "weight": 0.15, "rule_type": "time_based"},
            "historical_accuracy": {"score": 0.5, "weight": 0.15},
            "market_stability": {"score": 0.5, "weight": 0.2, "price_volatility": None, "sentiment_volatility": None},
        },
    }
    # 0.25 + 0.25 x 1.0 + 0.15 + 0.15 x 0.80 + 0.20 x 1.0
    assert result.history.overall == Decimal("0.97")
    assert result.shadow() == {
        "confidence": 0.97,
        "components": {
            "data_quality": {
                "score": 1.0,
                "weight": 0.25,
                "factors": {"mention_count_24h": 120, "has_sentiment": True, "competitor_count": 3},
            },
            "signal_agreement": {"score": 1.0, "weight": 0.25},
            "rule_confidence": {"score": 1.0, "weight": 0.15, "rule_type": "time_based"},
            "historical_accuracy": {"score": 0.8, "weight": 0.15},
            "market_stability": {"score": 1.0, "weight": 0.2, "price_volatility": 0.01, "sentiment_volatility": 0.02},
        },
    }


async def test_in_live_mode_the_session_backed_confidence_is_the_confidence(app, database, live):
    await database.price_changes(*STEADY_PRICES)
    await database.sentiments(*CALM_POSTS)
    await database.outcomes(POSITIVE, POSITIVE, POSITIVE, POSITIVE, NEGATIVE)
    signals = _signals(app, **RICH)
    price_impacts = app.SignalProcessor(None).calculate_price_impact(signals, None)

    result = await evaluate(app, database, signals, price_impacts)

    assert (result.mode, result.overall, result.snapshot.overall) == ("live", Decimal("0.97"), Decimal("0.70"))
    assert result.shadow() is None
    breakdown = result.breakdown()
    assert breakdown["overall"] == 0.97
    assert breakdown["components"]["signal_agreement"] == {"score": 1.0, "weight": 0.25}
    assert breakdown["components"]["historical_accuracy"] == {"score": 0.8, "weight": 0.15}
    assert breakdown["components"]["market_stability"] == {
        "score": 1.0,
        "weight": 0.2,
        "price_volatility": 0.01,
        "sentiment_volatility": 0.02,
    }


@pytest.mark.parametrize("value", ["Live", "LIVE", "on", "", None, True])
async def test_any_other_value_of_the_mode_means_shadow(app, database, monkeypatch, value):
    monkeypatch.setattr(app.confidence, "CONFIDENCE_HISTORY_MODE", value, raising=False)
    await database.price_changes(*STEADY_PRICES)

    result = await evaluate(app, database)

    assert (result.mode, result.overall) == ("shadow", Decimal("0.45"))
    assert result.history.overall == Decimal("0.55")


@pytest.mark.parametrize("mode", ["shadow", "live"])
async def test_calculate_and_the_breakdown_are_views_of_the_one_evaluation(app, database, monkeypatch, mode):
    monkeypatch.setattr(app.confidence, "CONFIDENCE_HISTORY_MODE", mode, raising=False)
    await database.price_changes(*STEADY_PRICES)
    signals = _signals(app, competitors=2)
    ids = {"user_id": database.user_id, "product_id": database.product_id}

    async with database.sessions() as db:
        calculator = app.confidence.ConfidenceCalculator(db)
        result = await calculator.evaluate(signals, {}, "competitor_relative", **ids)
        confidence = await calculator.calculate(signals, {}, "competitor_relative", **ids)
        breakdown = await calculator.get_confidence_breakdown(signals, {}, "competitor_relative", **ids)

    assert confidence == result.overall == Decimal({"shadow": "0.49", "live": "0.59"}[mode])
    assert breakdown == result.breakdown()
    assert breakdown["overall"] == float(confidence)


# ---------------------------------------------------------------------------
# A failed read
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("table", ["price_history", "sentiments", "recommendation_outcomes"])
async def test_a_failed_read_is_raised_not_swallowed(app, database, table):
    """RecommendationService runs evaluate() in a SAVEPOINT and catches the error outside it.
    Were the error caught in here, PostgreSQL would refuse the savepoint's RELEASE and the
    request's transaction would stay aborted (see tests/test_r3b_confidence_generation.py)."""
    async with database.sessions() as db:
        await db.execute(text(f"DROP TABLE {table}"))
        await db.commit()

    with pytest.raises(SQLAlchemyError):
        await evaluate(app, database)
