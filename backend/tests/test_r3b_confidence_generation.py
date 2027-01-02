"""
BUG-325 / audit-r2-4, review E1 and E-M1 (fixed 2026-12-16): what a generated recommendation is given.

RecommendationService now gives the confidence calculator its session, the merchant and the
product, so the calculator reads the merchant's outcomes and the product's price and sentiment
history (tests/test_r3b_confidence_history.py). What that changes for a recommendation:

  * Shadow mode (CONFIDENCE_HISTORY_MODE = "shadow", the default). Nothing a merchant can see:
    the stored confidence, its breakdown, requires_approval and the auto-apply that follows are
    what the code of before 2026-12-16 gives for the same inputs (`ConfidenceBefore` below is that
    code, verbatim; the competitor fallback's is its fixed 0.65). The session-backed result is
    stored beside it, in factors["confidence_shadow"] = {"confidence": ..., "components": {...}},
    on the rule path and on the competitor fallback.
  * Live mode: the session-backed result is the confidence, the competitor fallback's included
    (a recommendation without a rule: rule confidence and historical accuracy are neutral).
  * In both modes a highly volatile price sends the change to the merchant (CLAUDE.md: "High
    volatility signals: flag for manual review, do not auto-apply"): requires_approval is True
    and factors["manual_review_required"] says why, on the rule path and on the competitor
    fallback's. No automatic apply is attempted. Until 2027-01-02 posts that disagreed did, too
    (BUG-905).
  * A failed read costs the history only: the recommendation is created with neutral components,
    and the request's transaction stays usable.

The last point is tested on PostgreSQL's transaction rule, which SQLite does not have: after an
error every statement of the transaction is refused until ROLLBACK, or ROLLBACK TO a savepoint set
before the error. `PostgresTransaction` applies that rule to every statement the engine sends
(the technique of tests/integration_security/test_ie_dashboard_savepoints.py). The services run
the calculator's reads in a SAVEPOINT and catch the error outside the `async with` block: caught
inside it, the block would end with RELEASE SAVEPOINT, which PostgreSQL refuses in an aborted
transaction, and SQLAlchemy sends no ROLLBACK TO after a refused RELEASE
(test_an_error_caught_inside_the_savepoint_block_leaves_the_transaction_aborted).

Real services on a real AsyncSession (in-memory SQLite through aiosqlite). The Intelligence
Environment layer is switched off here (RecommendationService._try_ie_recommendation answers
None) except where a test says otherwise, and the automatic apply is recorded, not run.
"""

from __future__ import annotations

import importlib
import logging
import re
import sqlite3
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import DateTime, event, func, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.exc import InternalError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

from models.competitor import Competitor
from models.competitor_product import CompetitorProduct
from models.integration import Integration, ProductIntegrationLink
from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.pricing_settings import PricingSettings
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
        PricingSettings,
        PriceRecommendation,
        PriceHistory,
        Sentiment,
        SocialMention,
        Competitor,
        CompetitorProduct,
        Integration,
        ProductIntegrationLink,
        RecommendationOutcome,
    )
]


# ---------------------------------------------------------------------------
# The confidence of before 2026-12-16
# ---------------------------------------------------------------------------


class ConfidenceBefore:
    """
    ConfidenceCalculator as RecommendationService reached it before 2026-12-16: built without a
    session and called without ids. Verbatim from services/pricing/confidence_calculator.py at
    commit dae210e, less the two branches a calculator without a session never took (historical
    accuracy and market stability returned Decimal("0.5")).
    """

    MIN_MENTIONS_FOR_HIGH_CONFIDENCE = 100
    MIN_MENTIONS_FOR_MEDIUM_CONFIDENCE = 25

    @classmethod
    def calculate(cls, signals, price_impacts: dict, triggered_rule_type: str | None = None) -> Decimal:
        data_quality = cls._score_data_quality(signals)
        signal_agreement = cls._score_signal_agreement(price_impacts)
        rule_confidence = cls._score_rule_confidence(triggered_rule_type, signals)
        historical_accuracy = Decimal("0.5")
        market_stability = Decimal("0.5")

        confidence = (
            data_quality * Decimal("0.25")
            + signal_agreement * Decimal("0.25")
            + rule_confidence * Decimal("0.15")
            + historical_accuracy * Decimal("0.15")
            + market_stability * Decimal("0.20")
        )

        confidence = max(Decimal("0.0"), min(Decimal("1.0"), confidence))
        return confidence.quantize(Decimal("0.01"))

    @classmethod
    def _score_data_quality(cls, signals) -> Decimal:
        score = Decimal("0.0")

        if signals.mention_count_24h >= cls.MIN_MENTIONS_FOR_HIGH_CONFIDENCE:
            score += Decimal("0.4")
        elif signals.mention_count_24h >= cls.MIN_MENTIONS_FOR_MEDIUM_CONFIDENCE:
            score += Decimal("0.25")
        elif signals.mention_count_24h > 0:
            score += Decimal("0.1")

        if signals.sentiment_score is not None:
            score += Decimal("0.2")
            if signals.sentiment_change_24h is not None:
                score += Decimal("0.1")

        if signals.competitor_prices:
            if len(signals.competitor_prices) >= 3:
                score += Decimal("0.3")
            elif len(signals.competitor_prices) >= 1:
                score += Decimal("0.2")

        return min(score, Decimal("1.0"))

    @classmethod
    def _score_signal_agreement(cls, price_impacts: dict) -> Decimal:
        contributions = []

        for key, impact in price_impacts.items():
            if key == "total_contribution_percent":
                continue
            if isinstance(impact, dict) and "contribution_percent" in impact:
                contributions.append(impact["contribution_percent"])

        if not contributions:
            return Decimal("0.5")

        positive = sum(1 for c in contributions if c > 0)
        negative = sum(1 for c in contributions if c < 0)

        total = len(contributions)

        if positive == total or negative == total:
            return Decimal("1.0")

        majority = max(positive, negative)
        agreement_ratio = majority / total

        if agreement_ratio >= 0.75:
            return Decimal("0.8")
        elif agreement_ratio >= 0.5:
            return Decimal("0.6")
        else:
            return Decimal("0.3")

    @classmethod
    def _score_rule_confidence(cls, rule_type: str | None, signals) -> Decimal:
        if rule_type is None:
            return Decimal("0.5")

        if rule_type == "sentiment_threshold":
            if signals.mention_count_24h >= cls.MIN_MENTIONS_FOR_HIGH_CONFIDENCE:
                return Decimal("0.9")
            elif signals.mention_count_24h >= cls.MIN_MENTIONS_FOR_MEDIUM_CONFIDENCE:
                return Decimal("0.7")
            return Decimal("0.5")

        elif rule_type == "competitor_relative":
            if signals.competitor_prices:
                return Decimal("0.95")
            return Decimal("0.3")

        elif rule_type == "time_based":
            return Decimal("1.0")

        elif rule_type == "volume_surge":
            if signals.mention_baseline > 0:
                surge_ratio = signals.mention_count_24h / signals.mention_baseline
                if surge_ratio >= 3.0:
                    return Decimal("0.9")
                elif surge_ratio >= 2.0:
                    return Decimal("0.75")
                return Decimal("0.6")
            return Decimal("0.5")

        elif rule_type == "viral_detection":
            if signals.viral_reach >= 100000:
                return Decimal("0.9")
            elif signals.viral_reach >= 50000:
                return Decimal("0.75")
            return Decimal("0.6")

        return Decimal("0.5")

    @classmethod
    def get_confidence_breakdown(cls, signals, price_impacts: dict, triggered_rule_type: str | None = None) -> dict:
        return {
            "overall": float(cls.calculate(signals, price_impacts, triggered_rule_type)),
            "components": {
                "data_quality": {
                    "score": float(cls._score_data_quality(signals)),
                    "weight": 0.25,
                    "factors": {
                        "mention_count_24h": signals.mention_count_24h,
                        "has_sentiment": signals.sentiment_score is not None,
                        "competitor_count": len(signals.competitor_prices),
                    },
                },
                "signal_agreement": {
                    "score": float(cls._score_signal_agreement(price_impacts)),
                    "weight": 0.25,
                },
                "rule_confidence": {
                    "score": float(cls._score_rule_confidence(triggered_rule_type, signals)),
                    "weight": 0.15,
                    "rule_type": triggered_rule_type,
                },
                "historical_accuracy": {
                    "score": float(Decimal("0.5")),
                    "weight": 0.15,
                },
                "market_stability": {
                    "score": float(Decimal("0.5")),
                    "weight": 0.20,
                    "price_volatility": None,
                    "sentiment_volatility": None,
                },
            },
        }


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
# PostgreSQL's rule for a transaction after an error
# ---------------------------------------------------------------------------


class InFailedSqlTransaction(sqlite3.InternalError):
    """SQLSTATE 25P02: a statement sent in an aborted transaction."""


class QueryCanceled(sqlite3.OperationalError):
    """SQLSTATE 57014, e.g. statement_timeout."""


ABORTED = "current transaction is aborted, commands ignored until end of transaction block"
# What a failing read is answered with. A database error quotes whatever the server says: the
# logs must not repeat it.
SERVER_TEXT = "canceling statement due to statement timeout (host=db-7.internal user=pricing_rw)"

_SAVEPOINT = re.compile(r"\s*SAVEPOINT\s+(\w+)\s*$", re.IGNORECASE)
_RELEASE = re.compile(r"\s*RELEASE\s+SAVEPOINT\s+(\w+)\s*$", re.IGNORECASE)
_ROLLBACK_TO = re.compile(r"\s*ROLLBACK\s+TO\s+SAVEPOINT\s+(\w+)\s*$", re.IGNORECASE)


class PostgresTransaction:
    """
    PostgreSQL's rule, applied to every statement an SQLite engine runs: once a statement has
    failed, every later one is refused with InFailedSqlTransaction (SAVEPOINT and RELEASE
    SAVEPOINT included) until the transaction ends, or ROLLBACK TO SAVEPOINT names a savepoint
    set before the error. SQLite itself goes on after an error as if nothing had happened.

    fail(marker): from then on every statement containing `marker` fails with QueryCanceled, as
    the server would answer it (the statement is not run). `sent`: every statement, in order;
    `refused`: those refused because the transaction was aborted.
    """

    def __init__(self, engine):
        self.sent: list[str] = []
        self.refused: list[str] = []
        self.aborted = False
        self.savepoints: list[str] = []
        self._failing: list[str] = []
        sync_engine = engine.sync_engine

        @event.listens_for(sync_engine, "connect")
        def _sqlalchemy_begins(dbapi_connection, _record):
            # SQLAlchemy's recipe for SAVEPOINT on SQLite: the driver must not open or end
            # transactions on its own; SQLAlchemy sends BEGIN (below).
            dbapi_connection.isolation_level = None

        @event.listens_for(sync_engine, "begin")
        def _begin(connection):
            connection.exec_driver_sql("BEGIN")

        @event.listens_for(sync_engine, "do_execute")
        def _execute(cursor, statement, parameters, _context):
            self._run(statement, lambda: cursor.execute(statement, parameters))
            return True

        @event.listens_for(sync_engine, "do_execute_no_params")
        def _execute_no_params(cursor, statement, _context):
            self._run(statement, lambda: cursor.execute(statement))
            return True

        @event.listens_for(sync_engine, "do_executemany")
        def _executemany(cursor, statement, parameters, _context):
            self._run(statement, lambda: cursor.executemany(statement, parameters))
            return True

        @event.listens_for(sync_engine, "commit")
        @event.listens_for(sync_engine, "rollback")
        def _ended(_connection):
            self.aborted = False
            self.savepoints.clear()

    def fail(self, marker: str) -> None:
        self._failing.append(marker)

    def _run(self, statement: str, execute) -> None:
        self.sent.append(statement)
        rollback_to = _ROLLBACK_TO.match(statement)
        if self.aborted and not (rollback_to and rollback_to.group(1) in self.savepoints):
            self.refused.append(statement)
            raise InFailedSqlTransaction(ABORTED)
        if any(marker in statement for marker in self._failing):
            self.aborted = True
            raise QueryCanceled(SERVER_TEXT)
        try:
            execute()
        except Exception:
            self.aborted = True
            raise
        if savepoint := _SAVEPOINT.match(statement):
            self.savepoints.append(savepoint.group(1))
        elif release := _RELEASE.match(statement):
            del self.savepoints[self._last(release.group(1)) :]
        elif rollback_to:
            del self.savepoints[self._last(rollback_to.group(1)) + 1 :]
            self.aborted = False

    def _last(self, name: str) -> int:
        return len(self.savepoints) - 1 - self.savepoints[::-1].index(name)

    def savepoint_statements(self) -> list[str]:
        return [statement for statement in self.sent if "SAVEPOINT" in statement.upper()]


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
            recommendations=importlib.import_module("services.pricing.recommendation_service"),
            fallback=importlib.import_module("services.pricing.competitor_fallback"),
            approval=importlib.import_module("services.pricing.approval_service"),
            MarketSignals=importlib.import_module("services.pricing.rule_evaluator").MarketSignals,
            SignalProcessor=importlib.import_module("services.pricing.signal_processor").SignalProcessor,
            SettingsService=importlib.import_module("services.pricing.settings_service").SettingsService,
        )
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


@pytest.fixture
def live(app, monkeypatch):
    """CONFIDENCE_HISTORY_MODE = "live" for this test."""
    monkeypatch.setattr(app.confidence, "CONFIDENCE_HISTORY_MODE", "live", raising=False)


@pytest.fixture
def auto_applies(app, monkeypatch):
    """The automatic applies attempted after generation (ApprovalService.auto_approve_and_apply
    is recorded, not run): the ids of the recommendations."""
    attempted = []

    async def auto_approve_and_apply(self, recommendation_id, user_id, **kwargs):
        attempted.append(recommendation_id)

    monkeypatch.setattr(app.approval.ApprovalService, "auto_approve_and_apply", auto_approve_and_apply)
    return attempted


@pytest.fixture
def warnings_logged():
    """The WARNING (and worse) records of the two generating services, as texts."""
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = _Collect(level=logging.WARNING)
    loggers = [
        logging.getLogger(name)
        for name in ("services.pricing.recommendation_service", "services.pricing.competitor_fallback")
    ]
    before = [(logger.level, logger.disabled) for logger in loggers]
    for logger in loggers:
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.disabled = False
    yield SimpleNamespace(texts=lambda: [record.getMessage() for record in records], records=records)
    for logger, (level, disabled) in zip(loggers, before):
        logger.removeHandler(handler)
        logger.setLevel(level)
        logger.disabled = disabled


# ---------------------------------------------------------------------------
# The database
# ---------------------------------------------------------------------------

# 3 price changes within 14 days: 50.00, 50.50, 51.00 (coefficient of variation 0.01).
STEADY_PRICES = (("50.00", 6), ("50.50", 4), ("51.00", 2))
# 40.00, 50.00, 60.00: a coefficient of variation of 0.16, over the 15 % threshold.
SWINGING_PRICES = (("40.00", 6), ("50.00", 4), ("60.00", 2))
# 45.00, 50.00, 55.00: 0.08, between the thresholds (market stability 0.79 on its own).
MOVING_PRICES = (("45.00", 6), ("50.00", 4), ("55.00", 2))
# 5 analysed posts within 7 days, standard deviation 0.03: sentiment volatility 0.02.
CALM_POSTS = (("0.500", 5), ("0.550", 4), ("0.450", 3), ("0.520", 2), ("0.480", 1))
# Standard deviation 0.72: sentiment volatility 0.36.
SWINGING_POSTS = (("-0.800", 5), ("0.800", 4), ("-0.800", 3), ("0.800", 2), ("0.000", 1))

POSITIVE, NEGATIVE = OutcomeLabel.POSITIVE, OutcomeLabel.NEGATIVE
MOSTLY_RIGHT = (POSITIVE, POSITIVE, POSITIVE, POSITIVE, NEGATIVE)  # historical accuracy 0.80
ALWAYS_WRONG = (NEGATIVE,) * 5  # 0.00


@dataclass
class Database:
    sessions: async_sessionmaker
    pg: PostgresTransaction
    user_id: UUID
    product_id: UUID
    rule_id: UUID | None = None

    async def add(self, *rows) -> None:
        async with self.sessions() as db:
            for row in rows:
                db.add(row)
                await db.flush()
            await db.commit()

    async def rule(self, rule_type: RuleType, **values) -> None:
        """The merchant's one rule: of `rule_type`, lowering the price by 2 % unless told otherwise."""
        now = datetime.now(UTC)
        self.rule_id = uuid4()
        values.setdefault("action", RuleAction.DECREASE_PERCENT)
        values.setdefault("action_value", Decimal("2.00"))
        await self.add(
            PricingRule(
                id=self.rule_id,
                user_id=self.user_id,
                name="The rule",
                rule_type=rule_type,
                applies_to_all_products=True,
                created_at=now,
                updated_at=now,
                **values,
            )
        )

    async def settings(self, **values) -> None:
        """Change the merchant's pricing settings."""
        async with self.sessions() as db:
            stored = (
                (await db.execute(select(PricingSettings).where(PricingSettings.user_id == self.user_id)))
                .scalars()
                .one()
            )
            for name, value in values.items():
                setattr(stored, name, value)
            await db.commit()

    async def price_changes(self, *changes) -> None:
        """PriceHistory rows of the product: (new price, days ago) each."""
        now = datetime.now(UTC)
        await self.add(
            *(
                PriceHistory(
                    user_id=self.user_id,
                    product_id=self.product_id,
                    old_price=Decimal("50.00"),
                    new_price=Decimal(new_price),
                    change_percent=Decimal("0.00"),
                    change_reason=ChangeReason.MANUAL.value,
                    created_at=now - timedelta(days=days_ago, minutes=number),
                )
                for number, (new_price, days_ago) in enumerate(changes)
            )
        )

    async def sentiments(self, *posts, hours_ago: bool = False) -> None:
        """Sentiment rows of the product: (compound score, days ago) each, or hours ago."""
        now = datetime.now(UTC)
        await self.add(
            *(
                Sentiment(
                    product_id=self.product_id,
                    source="reddit",
                    raw_text="post",
                    compound_score=Decimal(score),
                    positive_score=Decimal("0.300"),
                    negative_score=Decimal("0.100"),
                    neutral_score=Decimal("0.600"),
                    analyzed_at=now
                    - (timedelta(hours=ago) if hours_ago else timedelta(days=ago))
                    - timedelta(minutes=number),
                )
                for number, (score, ago) in enumerate(posts)
            )
        )

    async def outcomes(self, *labels: OutcomeLabel, rule_type: str) -> None:
        """Labelled outcomes of the merchant's earlier recommendations of the rule type."""
        moment = datetime.now(UTC) - timedelta(days=3)
        await self.add(
            *(
                RecommendationOutcome(
                    user_id=self.user_id,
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

    async def competitor_price(self, price: str) -> UUID:
        """A competitor selling the product at `price`."""
        competitor_id = uuid4()
        await self.add(
            Competitor(id=competitor_id, user_id=self.user_id, name="Rival"),
            CompetitorProduct(
                product_id=self.product_id,
                competitor_id=competitor_id,
                competitor_product_name="Their serum",
                competitor_product_url="https://rival.example/serum",
                current_price=Decimal(price),
            ),
        )
        return competitor_id

    async def recommendations(self) -> list[PriceRecommendation]:
        async with self.sessions() as db:
            return list((await db.execute(select(PriceRecommendation))).scalars().all())


@pytest_asyncio.fixture
async def database():
    """
    A fresh in-memory database per test, under PostgreSQL's transaction rule (`database.pg`): a
    merchant with auto-approval on (confidence 0.70, -10 % / +5 %, no blackout hours) and one
    product at 50.00. No rule, no history.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    pg = PostgresTransaction(engine)
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    database = Database(
        sessions=async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False),
        pg=pg,
        user_id=uuid4(),
        product_id=uuid4(),
    )
    now = datetime.now(UTC)
    await database.add(
        User(id=database.user_id, email="owner@example.com", username="owner", hashed_password="x", is_active=True),
        Product(
            id=database.product_id,
            user_id=database.user_id,
            name="Serum",
            sku="SKU-1",
            current_price=Decimal("50.00"),
            auto_pricing_enabled=True,
            created_at=now,
            updated_at=now,
        ),
        PricingSettings(
            user_id=database.user_id,
            auto_approve_enabled=True,
            auto_approve_min_confidence=Decimal("0.70"),
            auto_approve_max_increase=Decimal("5.00"),
            auto_approve_max_decrease=Decimal("10.00"),
            max_auto_changes_per_day=0,
            # No blackout hours: 0-0 is an empty window (start <= hour < end never holds).
            blackout_hours_start=0,
            blackout_hours_end=0,
            require_approval_above_price=None,
        ),
    )
    pg.sent.clear()
    yield database
    await engine.dispose()


def signals_of(app, competitors: int = 0, **values):
    """MarketSignals with `competitors` competitor prices."""
    return app.MarketSignals(
        competitor_prices={uuid4(): Decimal("48.00") + number for number in range(competitors)}, **values
    )


async def generate_for_rule(app, database, signals, *, ie_result=None, db=None):
    """
    RecommendationService._create_rule_based_recommendation() for the merchant's product and
    rule, as generate_recommendation() calls it once the rule has matched `signals`. With `db`,
    in that session (left open); else in one of its own.
    """

    async def run(session):
        service = app.recommendations.RecommendationService(session)
        service._try_ie_recommendation = AsyncMock(return_value=ie_result)
        product = await session.get(Product, database.product_id)
        rule = await session.get(PricingRule, database.rule_id)
        return await service._create_rule_based_recommendation(
            product, database.user_id, rule, {"rule_type": rule.rule_type.value}, signals
        )

    if db is not None:
        return await run(db)
    async with database.sessions() as session:
        return await run(session)


# ---------------------------------------------------------------------------
# Shadow mode: the confidence, and what it decides, are those of before
# ---------------------------------------------------------------------------

RICH = {
    "sentiment_score": Decimal("0.8"),
    "sentiment_change_24h": Decimal("0.1"),
    "mention_count_24h": 120,
    "mention_baseline": 60,
    "competitors": 3,
}
# As RICH, with a sentiment that points the other way: the two impacts disagree.
RICH_OPPOSED = {**RICH, "sentiment_score": Decimal("-0.2")}
FAVOURABLE = {"prices": STEADY_PRICES, "posts": CALM_POSTS, "outcomes": MOSTLY_RIGHT}
UNFAVOURABLE = {"prices": MOVING_PRICES, "posts": (), "outcomes": ALWAYS_WRONG}
NO_HISTORY = {"prices": (), "posts": (), "outcomes": ()}

SHADOW = [
    # (rule type, signals, history, the merchant's threshold, before, session-backed)
    pytest.param(RuleType.TIME_BASED, RICH, NO_HISTORY, "0.70", "0.70", "0.82", id="rich data, no history"),
    pytest.param(
        RuleType.TIME_BASED,
        RICH_OPPOSED,
        UNFAVOURABLE,
        "0.70",
        "0.70",
        "0.63",
        id="auto-approved as before, where history says less",
    ),
    pytest.param(
        RuleType.COMPETITOR_RELATIVE,
        {"competitors": 3},
        FAVOURABLE,
        "0.60",
        "0.52",
        "0.66",
        id="left to the merchant as before, where history says more",
    ),
    pytest.param(
        RuleType.SENTIMENT_THRESHOLD,
        {
            "sentiment_score": Decimal("0.8"),
            "sentiment_change_24h": Decimal("0.1"),
            "mention_count_24h": 30,
            "competitors": 1,
        },
        FAVOURABLE,
        "0.65",
        "0.59",
        "0.74",
        id="sentiment rule, favourable history",
    ),
    pytest.param(
        RuleType.VOLUME_SURGE,
        {"sentiment_score": Decimal("0.7"), "mention_count_24h": 150, "mention_baseline": 50},
        NO_HISTORY,
        "0.60",
        "0.58",
        "0.71",
        id="left to the merchant as before, where the impacts agree",
    ),
    pytest.param(
        RuleType.VIRAL_DETECTION,
        {"viral_detected": True, "viral_reach": 120000, "mention_count_24h": 10},
        NO_HISTORY,
        "0.40",
        "0.46",
        "0.46",
        id="viral rule, no history",
    ),
    pytest.param(RuleType.COMPETITOR_RELATIVE, {"competitors": 2}, NO_HISTORY, "0.50", "0.49", "0.49", id="just under"),
]


@pytest.mark.parametrize(("rule_type", "values", "history", "threshold", "before", "session_backed"), SHADOW)
async def test_in_shadow_mode_a_recommendation_is_given_what_it_was_given_before(
    app, database, auto_applies, rule_type, values, history, threshold, before, session_backed
):
    await database.rule(rule_type)
    await database.settings(auto_approve_min_confidence=Decimal(threshold))
    await database.price_changes(*history["prices"])
    await database.sentiments(*history["posts"])
    await database.outcomes(*history["outcomes"], rule_type=rule_type.value)
    signals = signals_of(app, **values)

    recommendation = await generate_for_rule(app, database, signals)

    # What the code of before 2026-12-16 gives for the same signals, product and settings.
    price_impacts = app.SignalProcessor(None).calculate_price_impact(signals, None)
    confidence_before = ConfidenceBefore.calculate(signals, price_impacts, rule_type.value)
    assert confidence_before == Decimal(before)
    async with database.sessions() as db:
        product = await db.get(Product, database.product_id)
        settings = await app.SettingsService(db).get_or_create(database.user_id)
        approval_before = app.SettingsService(db).check_requires_approval(
            product, recommendation.change_percent, confidence_before, settings
        )
    assert approval_before is (Decimal(before) < Decimal(threshold))

    (stored,) = await database.recommendations()
    assert stored.id == recommendation.id
    assert (stored.confidence_score, stored.requires_approval) == (confidence_before, approval_before)
    assert stored.factors["confidence_breakdown"] == ConfidenceBefore.get_confidence_breakdown(
        signals, price_impacts, rule_type.value
    )
    assert "manual_review_required" not in stored.factors
    # The automatic apply follows the stored decision, as before.
    assert auto_applies == ([] if approval_before else [recommendation.id])
    # The evidence chain was built from the confidence in force, as before.
    evidence = stored.factors["strategist_evidence"]
    assert evidence["confidence_score"] == float(confidence_before)
    assert evidence["factors"]["confidence_breakdown"] == stored.factors["confidence_breakdown"]
    assert "confidence_shadow" not in evidence["factors"]

    # Beside it, unused: the session-backed confidence.
    shadow = stored.factors["confidence_shadow"]
    assert set(shadow) == {"confidence", "components"}
    assert shadow["confidence"] == float(Decimal(session_backed))
    assert set(shadow["components"]) == set(stored.factors["confidence_breakdown"]["components"])


async def test_the_shadow_record_holds_the_session_backed_components(app, database, auto_applies):
    await database.rule(RuleType.COMPETITOR_RELATIVE)
    await database.price_changes(*STEADY_PRICES)
    await database.sentiments(*CALM_POSTS)
    await database.outcomes(*MOSTLY_RIGHT, rule_type="competitor_relative")

    recommendation = await generate_for_rule(app, database, signals_of(app, competitors=3))

    assert recommendation.confidence_score == Decimal("0.52")
    assert recommendation.factors["confidence_shadow"] == {
        "confidence": 0.66,
        "components": {
            "data_quality": {
                "score": 0.3,
                "weight": 0.25,
                "factors": {"mention_count_24h": 0, "has_sentiment": False, "competitor_count": 3},
            },
            "signal_agreement": {"score": 0.5, "weight": 0.25},
            "rule_confidence": {"score": 0.95, "weight": 0.15, "rule_type": "competitor_relative"},
            "historical_accuracy": {"score": 0.8, "weight": 0.15},
            "market_stability": {"score": 1.0, "weight": 0.2, "price_volatility": 0.01, "sentiment_volatility": 0.02},
        },
    }


def savepoints(confidence: str, total_change: str) -> list[str]:
    """The savepoint statements of one generation, and how each savepoint ended: the confidence's
    reads, then those of the limit on the total change (BUG-923)."""
    return [
        statement
        for number, end in ((1, confidence), (2, total_change))
        for statement in (f"SAVEPOINT sa_savepoint_{number}", f"{end} SAVEPOINT sa_savepoint_{number}")
    ]


async def test_the_reads_run_once_in_a_savepoint_that_is_released(app, database, auto_applies):
    await database.rule(RuleType.TIME_BASED)
    await database.price_changes(*STEADY_PRICES)

    await generate_for_rule(app, database, signals_of(app, **RICH))

    assert database.pg.savepoint_statements() == savepoints("RELEASE", "RELEASE")
    sent = database.pg.sent[: database.pg.sent.index("SAVEPOINT sa_savepoint_2")]
    opened, released = sent.index("SAVEPOINT sa_savepoint_1"), sent.index("RELEASE SAVEPOINT sa_savepoint_1")
    for table in ("price_history", "sentiments", "recommendation_outcomes"):
        reads = [number for number, statement in enumerate(sent) if f"FROM {table}" in statement]
        assert len(reads) == 1 and opened < reads[0] < released, (table, sent)
    assert database.pg.refused == []


# ---------------------------------------------------------------------------
# Live mode
# ---------------------------------------------------------------------------


async def test_in_live_mode_the_session_backed_confidence_decides(app, database, auto_applies, live):
    """The scenario shadow mode leaves to the merchant: 0.52 before, 0.66 with the history."""
    await database.rule(RuleType.COMPETITOR_RELATIVE)
    await database.settings(auto_approve_min_confidence=Decimal("0.60"))
    await database.price_changes(*STEADY_PRICES)
    await database.sentiments(*CALM_POSTS)
    await database.outcomes(*MOSTLY_RIGHT, rule_type="competitor_relative")

    recommendation = await generate_for_rule(app, database, signals_of(app, competitors=3))

    (stored,) = await database.recommendations()
    assert (stored.confidence_score, stored.requires_approval) == (Decimal("0.66"), False)
    assert auto_applies == [recommendation.id]
    assert "confidence_shadow" not in stored.factors
    breakdown = stored.factors["confidence_breakdown"]
    assert breakdown["overall"] == 0.66
    assert breakdown["components"]["historical_accuracy"]["score"] == 0.8
    assert breakdown["components"]["market_stability"] == {
        "score": 1.0,
        "weight": 0.2,
        "price_volatility": 0.01,
        "sentiment_volatility": 0.02,
    }
    assert stored.factors["strategist_evidence"]["confidence_score"] == 0.66


# ---------------------------------------------------------------------------
# High volatility: manual review, in both modes (the price's; what the posts say is not asked, BUG-905)
# ---------------------------------------------------------------------------

VOLATILE_PRICE = {"source": "price_volatility", "price": 0.16, "threshold": 0.15}

WHATEVER_THE_POSTS = pytest.mark.parametrize(
    "posts", [(), SWINGING_POSTS, CALM_POSTS], ids=["no posts", "they disagree", "they agree"]
)


@pytest.mark.parametrize("mode", ["shadow", "live"])
@WHATEVER_THE_POSTS
async def test_a_volatile_price_sends_the_change_to_the_merchant(app, database, auto_applies, monkeypatch, mode, posts):
    """Rich data on a time rule: 0.70 before, at the merchant's threshold, so the change was
    applied at once. With a volatile history it is the merchant's to review, whatever the mode."""
    monkeypatch.setattr(app.confidence, "CONFIDENCE_HISTORY_MODE", mode, raising=False)
    await database.rule(RuleType.TIME_BASED)
    await database.settings(auto_approve_min_confidence=Decimal("0.50"))
    await database.price_changes(*SWINGING_PRICES)
    await database.sentiments(*posts)

    recommendation = await generate_for_rule(app, database, signals_of(app, **RICH))

    (stored,) = await database.recommendations()
    assert stored.requires_approval is True
    assert stored.factors["manual_review_required"] == VOLATILE_PRICE
    assert stored.status == RecommendationStatus.PENDING
    assert auto_applies == []
    # The confidence itself is over the threshold in either mode: the flag is what holds it.
    assert stored.confidence_score >= Decimal("0.50")
    if mode == "shadow":
        assert stored.confidence_score == Decimal("0.70")
    assert recommendation.requires_approval is True


async def test_a_steady_market_is_not_flagged(app, database, auto_applies):
    await database.rule(RuleType.TIME_BASED)
    await database.price_changes(*STEADY_PRICES)
    await database.sentiments(*CALM_POSTS)

    recommendation = await generate_for_rule(app, database, signals_of(app, **RICH))

    assert (recommendation.confidence_score, recommendation.requires_approval) == (Decimal("0.70"), False)
    assert "manual_review_required" not in recommendation.factors
    assert auto_applies == [recommendation.id]


async def test_the_flag_holds_when_the_intelligence_environment_supplies_the_confidence(app, database, auto_applies):
    """The IE layer replaces the price and the confidence (0.91 here). Not the guardrail."""
    await database.rule(RuleType.TIME_BASED)
    await database.price_changes(*SWINGING_PRICES)
    ie_result = SimpleNamespace(
        suggested_price=49.50,
        calibrated_confidence=0.91,
        raw_confidence=0.80,
        current_price=50.0,
        status=SimpleNamespace(value="success"),
        pipeline_version="ie-test",
        total_duration_ms=1.0,
        experiment=None,
        calibration=None,
        warnings=[],
        timings=[],
    )

    recommendation = await generate_for_rule(app, database, signals_of(app, **RICH), ie_result=ie_result)

    (stored,) = await database.recommendations()
    assert (stored.recommended_price, stored.confidence_score) == (Decimal("49.50"), Decimal("0.91"))
    assert stored.requires_approval is True
    assert stored.factors["manual_review_required"] == VOLATILE_PRICE
    assert auto_applies == []
    assert recommendation.id == stored.id


# ---------------------------------------------------------------------------
# The whole of generate_recommendation(), on rows
# ---------------------------------------------------------------------------


async def test_generate_recommendation_applies_the_change_of_a_product_whose_posts_disagree(
    app, database, auto_applies
):
    """Signals gathered from the rows, the rule matched on them, the calculator given the session:
    six posts of the last day average 0.667 (over the rule's 0.60) and are 0.36 apart (BUG-905)."""
    await database.rule(
        RuleType.SENTIMENT_THRESHOLD,
        sentiment_threshold=Decimal("0.60"),
        sentiment_direction="above",
        action=RuleAction.INCREASE_PERCENT,
        action_value=Decimal("3.00"),
    )
    await database.settings(auto_approve_min_confidence=Decimal("0.40"))
    posts = (("1.000", 6), ("0.200", 5), ("1.000", 4), ("0.200", 3), ("1.000", 2), ("0.600", 1))
    await database.sentiments(*posts, hours_ago=True)

    async with database.sessions() as db:
        service = app.recommendations.RecommendationService(db)
        service._try_ie_recommendation = AsyncMock(return_value=None)
        product = await db.get(Product, database.product_id)
        recommendation = await service.generate_recommendation(product, database.user_id)

    assert recommendation is not None
    (stored,) = await database.recommendations()
    assert (stored.triggered_rule_id, stored.recommended_price) == (database.rule_id, Decimal("51.50"))
    # 0.42 as before: over the merchant's 0.40, and a 3 % increase is within their 5 %.
    assert stored.confidence_score == Decimal("0.42")
    assert stored.requires_approval is False
    assert "manual_review_required" not in stored.factors
    assert stored.factors["confidence_shadow"]["components"]["market_stability"]["sentiment_volatility"] == 0.18
    assert auto_applies == [recommendation.id]
    assert database.pg.refused == []


async def test_generate_recommendation_without_the_swing_applies_as_before(app, database, auto_applies):
    await database.rule(
        RuleType.SENTIMENT_THRESHOLD,
        sentiment_threshold=Decimal("0.60"),
        sentiment_direction="above",
        action=RuleAction.INCREASE_PERCENT,
        action_value=Decimal("3.00"),
    )
    await database.settings(auto_approve_min_confidence=Decimal("0.40"))
    posts = (("0.800", 6), ("0.820", 5), ("0.780", 4), ("0.810", 3), ("0.790", 2), ("0.800", 1))
    await database.sentiments(*posts, hours_ago=True)

    async with database.sessions() as db:
        service = app.recommendations.RecommendationService(db)
        service._try_ie_recommendation = AsyncMock(return_value=None)
        product = await db.get(Product, database.product_id)
        recommendation = await service.generate_recommendation(product, database.user_id)

    (stored,) = await database.recommendations()
    assert (stored.confidence_score, stored.requires_approval) == (Decimal("0.42"), False)
    assert "manual_review_required" not in stored.factors
    assert stored.factors["confidence_shadow"]["components"]["market_stability"] == {
        "score": 1.0,
        "weight": 0.2,
        "price_volatility": None,
        "sentiment_volatility": 0.01,
    }
    assert auto_applies == [recommendation.id]


# ---------------------------------------------------------------------------
# The competitor fallback
# ---------------------------------------------------------------------------


def fallback_signals(app, competitors: int = 1, **values):
    """MarketSignals of the fallback: `competitors` competitors, each selling the product at 60.00."""
    return app.MarketSignals(competitor_prices={uuid4(): Decimal("60.00") for _ in range(competitors)}, **values)


async def generate_fallback(app, database, db=None, signals=None):
    """CompetitorFallbackService.generate() for the product at 50.00 against a competitor at
    60.00 (`signals`, by default that competitor alone): a 5 % increase to 52.50, at the
    fallback's fixed confidence of 0.65 in shadow mode."""
    signals = signals or fallback_signals(app)

    async def run(session):
        product = await session.get(Product, database.product_id)
        return await app.fallback.CompetitorFallbackService(session).generate(product, database.user_id, signals)

    if db is not None:
        return await run(db)
    async with database.sessions() as session:
        return await run(session)


# The fallback's own breakdown, as it has always been stored.
FALLBACK_BREAKDOWN = {
    "base_confidence": 0.65,
    "reason": "competitor_only",
    "note": "Lower confidence - based on competitor price only, no sentiment data",
}
# 120 mentions, a sentiment and its change, and (with 3 competitors) data quality 1.0.
FALLBACK_RICH = {"sentiment_score": Decimal("0.8"), "sentiment_change_24h": Decimal("0.1"), "mention_count_24h": 120}


def fallback_session_backed(data_quality: float, data_factors: dict, confidence: float) -> dict:
    """
    The session-backed confidence of a fallback in a steady market (STEADY_PRICES, CALM_POSTS):
    no rule, so rule confidence and historical accuracy are neutral (no outcome is read); one
    impact (the competitor's), so the signal agreement is neutral too; market stability 1.0.
    """
    return {
        "confidence": confidence,
        "components": {
            "data_quality": {"score": data_quality, "weight": 0.25, "factors": data_factors},
            "signal_agreement": {"score": 0.5, "weight": 0.25},
            "rule_confidence": {"score": 0.5, "weight": 0.15, "rule_type": None},
            "historical_accuracy": {"score": 0.5, "weight": 0.15},
            "market_stability": {"score": 1.0, "weight": 0.2, "price_volatility": 0.01, "sentiment_volatility": 0.02},
        },
    }


# 0.25 x 0.2 + 0.25 x 0.5 + 0.15 x 0.5 + 0.15 x 0.5 + 0.20 x 1.0 = 0.525, stored as 0.52.
SPARSE_FALLBACK = fallback_session_backed(
    0.2, {"mention_count_24h": 0, "has_sentiment": False, "competitor_count": 1}, 0.52
)
# 0.25 x 1.0 + 0.125 + 0.075 + 0.075 + 0.20 = 0.725, stored as 0.72.
RICH_FALLBACK = fallback_session_backed(
    1.0, {"mention_count_24h": 120, "has_sentiment": True, "competitor_count": 3}, 0.72
)

FALLBACKS = [
    # (signals, the merchant's threshold, the session-backed confidence)
    pytest.param({}, "0.60", SPARSE_FALLBACK, id="one competitor"),
    pytest.param({"competitors": 3, **FALLBACK_RICH}, "0.70", RICH_FALLBACK, id="rich data"),
]


@pytest.mark.parametrize(("values", "threshold", "session_backed"), FALLBACKS)
async def test_in_shadow_mode_the_fallback_keeps_its_fixed_confidence_and_stores_the_session_backed_one_beside_it(
    app, database, auto_applies, values, threshold, session_backed
):
    """The confidence in force is the fallback's fixed 0.65, and decides as before: applied at
    once under the merchant's 0.60, left to them at the default 0.70. Beside it, unused: the
    session-backed confidence, 0.52 with one competitor's price, 0.72 with rich data."""
    await database.settings(auto_approve_min_confidence=Decimal(threshold))
    await database.price_changes(*STEADY_PRICES)
    await database.sentiments(*CALM_POSTS)
    database.pg.sent.clear()

    recommendation = await generate_fallback(app, database, signals=fallback_signals(app, **values))

    (stored,) = await database.recommendations()
    approval_before = Decimal("0.65") < Decimal(threshold)
    assert (stored.recommended_price, stored.confidence_score) == (Decimal("52.50"), Decimal("0.65"))
    assert stored.requires_approval is approval_before
    assert auto_applies == ([] if approval_before else [recommendation.id])
    assert stored.factors["confidence_breakdown"] == FALLBACK_BREAKDOWN
    assert "manual_review_required" not in stored.factors
    # The evidence chain as before: the fixed confidence and the fallback's stand-in breakdown
    # (signal agreement 0.5, market stability 0.5, rule confidence 0.3).
    evidence = stored.factors["strategist_evidence"]
    assert evidence["confidence_score"] == 0.65
    assert evidence["factors"]["confidence_breakdown"] == FALLBACK_BREAKDOWN
    assert "confidence_shadow" not in evidence["factors"]
    analyst = stored.factors["analyst_evidence"]["confidence"]
    assert (analyst["elasticity"], analyst["position"], analyst["urgency"]) == (0.5, 0.5, 0.3)

    # Beside it, unused: the session-backed confidence.
    assert stored.factors["confidence_shadow"] == session_backed

    # Read once each, in one savepoint: the price history and the posts. No outcome: no rule type.
    assert database.pg.savepoint_statements() == savepoints("RELEASE", "RELEASE")
    sent = database.pg.sent[: database.pg.sent.index("SAVEPOINT sa_savepoint_2")]
    opened, released = sent.index("SAVEPOINT sa_savepoint_1"), sent.index("RELEASE SAVEPOINT sa_savepoint_1")
    for table in ("price_history", "sentiments"):
        reads = [number for number, statement in enumerate(sent) if f"FROM {table}" in statement]
        assert len(reads) == 1 and opened < reads[0] < released, (table, sent)
    assert not [statement for statement in sent if "FROM recommendation_outcomes" in statement]
    assert database.pg.refused == []


LIVE_FALLBACKS = [
    # (signals, the merchant's threshold, the session-backed confidence, left to the merchant)
    pytest.param({}, "0.60", SPARSE_FALLBACK, True, id="one competitor: 0.52, under the merchant's 0.60"),
    pytest.param(
        {"competitors": 3, **FALLBACK_RICH}, "0.70", RICH_FALLBACK, False, id="rich data: 0.72, over the default 0.70"
    ),
]


@pytest.mark.parametrize(("values", "threshold", "session_backed", "left_to_merchant"), LIVE_FALLBACKS)
async def test_in_live_mode_the_fallback_is_given_the_session_backed_confidence(
    app, database, auto_applies, live, values, threshold, session_backed, left_to_merchant
):
    """Live mode: the session-backed confidence replaces the fixed 0.65, lower with little data
    (the change goes to the merchant where it was applied at once), higher with much (applied at
    the default 0.70, which 0.65 never reached)."""
    await database.settings(auto_approve_min_confidence=Decimal(threshold))
    await database.price_changes(*STEADY_PRICES)
    await database.sentiments(*CALM_POSTS)

    recommendation = await generate_fallback(app, database, signals=fallback_signals(app, **values))

    (stored,) = await database.recommendations()
    confidence = session_backed["confidence"]
    assert (stored.recommended_price, stored.confidence_score) == (Decimal("52.50"), Decimal(str(confidence)))
    assert stored.requires_approval is left_to_merchant
    assert auto_applies == ([] if left_to_merchant else [recommendation.id])
    assert stored.factors["confidence_breakdown"] == {"overall": confidence, "components": session_backed["components"]}
    assert stored.factors["data_source"] == "competitor_only"
    assert "confidence_shadow" not in stored.factors
    assert "manual_review_required" not in stored.factors
    # The evidence chain is built from the confidence in force and its breakdown.
    assert stored.factors["strategist_evidence"]["confidence_score"] == confidence
    analyst = stored.factors["analyst_evidence"]["confidence"]
    data_quality = session_backed["components"]["data_quality"]["score"]
    assert (analyst["elasticity"], analyst["position"], analyst["urgency"], analyst["data_quality"]) == (
        0.5,
        1.0,
        0.5,
        data_quality,
    )


@WHATEVER_THE_POSTS
async def test_the_fallback_sends_a_volatile_price_to_the_merchant(app, database, auto_applies, posts):
    await database.settings(auto_approve_min_confidence=Decimal("0.60"))
    await database.price_changes(*SWINGING_PRICES)
    await database.sentiments(*posts)

    recommendation = await generate_fallback(app, database)

    (stored,) = await database.recommendations()
    assert (stored.recommended_price, stored.confidence_score) == (Decimal("52.50"), Decimal("0.65"))
    assert stored.requires_approval is True
    assert stored.factors["manual_review_required"] == VOLATILE_PRICE
    assert auto_applies == []
    assert recommendation.requires_approval is True
    assert database.pg.savepoint_statements() == savepoints("RELEASE", "RELEASE")


async def test_the_fallback_is_applied_when_only_the_posts_disagree(app, database, auto_applies):
    await database.settings(auto_approve_min_confidence=Decimal("0.60"))
    await database.price_changes(*STEADY_PRICES)
    await database.sentiments(*SWINGING_POSTS)

    recommendation = await generate_fallback(app, database)

    assert (recommendation.confidence_score, recommendation.requires_approval) == (Decimal("0.65"), False)
    assert "manual_review_required" not in recommendation.factors
    assert auto_applies == [recommendation.id]


async def test_generate_recommendation_flags_the_fallback_of_a_volatile_product(app, database, auto_applies):
    """No rule matches: the competitor fallback, from the competitor's price as stored."""
    await database.settings(auto_approve_min_confidence=Decimal("0.60"))
    await database.competitor_price("60.00")
    await database.price_changes(*SWINGING_PRICES)

    async with database.sessions() as db:
        product = await db.get(Product, database.product_id)
        recommendation = await app.recommendations.RecommendationService(db).generate_recommendation(
            product, database.user_id
        )

    assert recommendation is not None
    (stored,) = await database.recommendations()
    assert (stored.triggered_rule_id, stored.recommended_price) == (None, Decimal("52.50"))
    assert stored.factors["data_source"] == "competitor_only"
    assert stored.requires_approval is True
    assert stored.factors["manual_review_required"] == VOLATILE_PRICE
    assert auto_applies == []


# ---------------------------------------------------------------------------
# A failed read
# ---------------------------------------------------------------------------

READS = ["FROM price_history", "FROM sentiments", "FROM recommendation_outcomes"]


@pytest.mark.parametrize("failing_read", READS)
async def test_a_failed_read_costs_the_history_not_the_recommendation(
    app, database, auto_applies, warnings_logged, failing_read
):
    """The calculator's read fails with a database error (sqlalchemy.exc.OperationalError, raised
    inside ConfidenceCalculator). On PostgreSQL that aborts the transaction: the service must get
    back to its savepoint, or every statement after it (the settings, the INSERT) is refused."""
    await database.rule(RuleType.TIME_BASED)
    await database.price_changes(*SWINGING_PRICES)
    await database.outcomes(*MOSTLY_RIGHT, rule_type="time_based")
    database.pg.fail(failing_read)
    signals = signals_of(app, **RICH)

    async with database.sessions() as db:
        recommendation = await generate_for_rule(app, database, signals, db=db)
        # The session is still usable, in the transaction the request had.
        assert (await db.execute(select(func.count()).select_from(PriceRecommendation))).scalar_one() == 1
        assert (await db.get(Product, database.product_id)).current_price == Decimal("50.00")

    # Created, with the components neutral: the confidence of before, nothing flagged.
    (stored,) = await database.recommendations()
    assert stored.id == recommendation.id
    price_impacts = app.SignalProcessor(None).calculate_price_impact(signals, None)
    assert stored.confidence_score == ConfidenceBefore.calculate(signals, price_impacts, "time_based")
    assert stored.factors["confidence_breakdown"] == ConfidenceBefore.get_confidence_breakdown(
        signals, price_impacts, "time_based"
    )
    assert stored.requires_approval is False
    assert "manual_review_required" not in stored.factors
    # No session-backed result exists to store beside it.
    assert "confidence_shadow" not in stored.factors
    assert auto_applies == [recommendation.id]

    # The error left the block as an exception: SQLAlchemy rolled back to the savepoint. The total
    # change is read from the price history too.
    total_change = "ROLLBACK TO" if failing_read == READS[0] else "RELEASE"
    assert database.pg.savepoint_statements() == savepoints("ROLLBACK TO", total_change)
    assert database.pg.refused == []
    assert database.pg.aborted is False

    # Logged once: the product and the error's type, never its text or the statement.
    (warning,) = [message for message in warnings_logged.texts() if "onfidence" in message]
    assert str(database.product_id) in warning
    assert "OperationalError" in warning
    for leaked in ("statement timeout", "db-7.internal", "pricing_rw", "SELECT", "FROM"):
        assert leaked not in warning, warning


async def test_in_live_mode_a_failed_read_leaves_the_neutral_components(app, database, auto_applies, live):
    await database.rule(RuleType.COMPETITOR_RELATIVE)
    await database.price_changes(*STEADY_PRICES)
    database.pg.fail("FROM sentiments")

    recommendation = await generate_for_rule(app, database, signals_of(app, competitors=3))

    # 0.52: history and stability at 0.5, not the 0.62 the steady prices alone would give.
    assert recommendation.confidence_score == Decimal("0.52")
    components = recommendation.factors["confidence_breakdown"]["components"]
    assert components["historical_accuracy"]["score"] == 0.5
    assert components["market_stability"] == {
        "score": 0.5,
        "weight": 0.2,
        "price_volatility": None,
        "sentiment_volatility": None,
    }
    assert database.pg.refused == []


@pytest.mark.parametrize("failing_read", READS[:2])
async def test_a_failed_read_costs_the_fallback_its_flag_only(
    app, database, auto_applies, warnings_logged, failing_read
):
    await database.settings(auto_approve_min_confidence=Decimal("0.60"))
    await database.price_changes(*SWINGING_PRICES)
    database.pg.fail(failing_read)

    async with database.sessions() as db:
        recommendation = await generate_fallback(app, database, db=db)
        assert (await db.execute(select(func.count()).select_from(PriceRecommendation))).scalar_one() == 1

    (stored,) = await database.recommendations()
    assert (stored.id, stored.confidence_score) == (recommendation.id, Decimal("0.65"))
    assert stored.requires_approval is False
    assert "manual_review_required" not in stored.factors
    # No session-backed result exists to store beside it.
    assert "confidence_shadow" not in stored.factors
    assert stored.factors["confidence_breakdown"] == FALLBACK_BREAKDOWN
    # The automatic apply measures the price history again (ApprovalService._price_is_volatile).
    assert auto_applies == [recommendation.id]
    total_change = "ROLLBACK TO" if failing_read == READS[0] else "RELEASE"
    assert database.pg.savepoint_statements() == savepoints("ROLLBACK TO", total_change)
    assert database.pg.refused == []

    (warning,) = [message for message in warnings_logged.texts() if "olatility" in message]
    assert str(database.product_id) in warning
    assert "OperationalError" in warning
    for leaked in ("statement timeout", "db-7.internal", "pricing_rw", "SELECT", "FROM"):
        assert leaked not in warning, warning


async def test_in_live_mode_a_failed_read_leaves_the_fallback_the_neutral_components(app, database, auto_applies, live):
    await database.settings(auto_approve_min_confidence=Decimal("0.60"))
    await database.price_changes(*STEADY_PRICES)
    database.pg.fail("FROM sentiments")

    recommendation = await generate_fallback(app, database)

    # 0.425, stored as 0.42: market stability neutral, not the 1.0 the steady prices would give.
    assert recommendation.confidence_score == Decimal("0.42")
    assert recommendation.requires_approval is True
    components = recommendation.factors["confidence_breakdown"]["components"]
    assert components["market_stability"] == {
        "score": 0.5,
        "weight": 0.2,
        "price_volatility": None,
        "sentiment_volatility": None,
    }
    assert "confidence_shadow" not in recommendation.factors
    assert auto_applies == []
    assert database.pg.refused == []


# ---------------------------------------------------------------------------
# Why the error must leave the block
# ---------------------------------------------------------------------------


async def test_an_error_caught_inside_the_savepoint_block_leaves_the_transaction_aborted(database):
    """
    The double and SQLAlchemy, as on PostgreSQL. A read error caught inside
    `async with db.begin_nested():` ends the block with RELEASE SAVEPOINT, which is refused; no
    ROLLBACK TO follows, and the transaction stays aborted until it is rolled back as a whole.
    Hence the calculator catches nothing, and the services catch outside the block.
    """
    database.pg.fail("FROM sentiments")
    async with database.sessions() as db:
        await db.execute(select(func.count()).select_from(Product))

        with pytest.raises(InternalError, match="current transaction is aborted"):
            async with db.begin_nested():
                try:
                    await db.execute(text("SELECT count(*) FROM sentiments"))
                except OperationalError:
                    pass  # swallowed inside the block

        assert database.pg.savepoint_statements() == ["SAVEPOINT sa_savepoint_1", "RELEASE SAVEPOINT sa_savepoint_1"]
        assert database.pg.refused == ["RELEASE SAVEPOINT sa_savepoint_1"]
        with pytest.raises(InternalError, match="current transaction is aborted"):
            await db.execute(select(func.count()).select_from(Product))

        await db.rollback()
        assert (await db.execute(select(func.count()).select_from(Product))).scalar_one() == 1


async def test_the_same_error_leaving_the_block_keeps_the_transaction(database):
    database.pg.fail("FROM sentiments")
    async with database.sessions() as db:
        await db.execute(select(func.count()).select_from(Product))

        with pytest.raises(OperationalError):
            async with db.begin_nested():
                await db.execute(text("SELECT count(*) FROM sentiments"))

        assert database.pg.savepoint_statements() == [
            "SAVEPOINT sa_savepoint_1",
            "ROLLBACK TO SAVEPOINT sa_savepoint_1",
        ]
        assert database.pg.refused == []
        assert (await db.execute(select(func.count()).select_from(Product))).scalar_one() == 1
