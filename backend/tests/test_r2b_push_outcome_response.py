"""
The outcome responses send every field of the stored outcome (fixed 2026-12-11, BUG-478 backend
half, area push).

frontend/types/outcome.ts (RecommendationOutcome: "Matches: backend/models/recommendation_outcome.py")
and frontend/lib/api/outcomes.ts read the outcome's measurement windows (revenue_7d_after ...
revenue_lift_30d), the confidence decomposition (confidence_elasticity ...), the analyst snapshot,
the merchant's decision, the margins, the agents' evidence, product_category, store_platform,
measurement_status, recommendation_source and the average daily sales. OutcomeResponse
(schemas/pricing.py) sent none of them, so GET /api/v1/outcomes/ and GET /api/v1/outcomes/{id}
answered without them, and the dashboard read every one as undefined (BUG-107).

OutcomeResponse now has every column of RecommendationOutcome, with the model's defaults, and keeps
every field it had.

On a real AsyncSession (in-memory SQLite through aiosqlite). The route module is loaded from its
file on the real settings, like tests/test_auto_approval_failed_push.py does: run with test values
in the environment and without backend/.env, as CI does.
"""

import contextlib
import importlib
import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from slowapi.errors import RateLimitExceeded
from sqlalchemy import DateTime
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

from models.integration import Integration, ProductIntegrationLink
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.product import Product
from models.recommendation_outcome import OutcomeLabel, RecommendationOutcome
from models.user import User

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

# The first test pays for importing the models, the database layer and the services.
pytestmark = pytest.mark.timeout(180)

OUTCOMES_FILE = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "pricing" / "outcomes.py"
# Loaded under this name, without api/v1/routes/pricing/__init__.py. outcomes.py has absolute
# imports only; main.py mounts its router at /api/v1/outcomes.
OUTCOMES_MODULE = "r2b_push_outcome_response_outcomes"

MODELS = (User, Product, Integration, ProductIntegrationLink, PricingRule, PriceRecommendation, RecommendationOutcome)
TABLES = [model.__table__ for model in MODELS]

# Every column of the stored outcome: what the frontend's RecommendationOutcome type reads. Not
# price_applied_in, which only its measurement reads (BUG-1003).
COLUMNS = {column.key for column in RecommendationOutcome.__table__.columns} - {"price_applied_in"}

# The fields OutcomeResponse sent before 2026-12-11: it keeps all of them.
FIELDS_BEFORE = {
    "id",
    "user_id",
    "recommendation_id",
    "product_id",
    "rule_id",
    "rule_type",
    "price_before",
    "price_after",
    "price_change_percent",
    "sales_count_before",
    "units_sold_before",
    "revenue_before",
    "sales_count_after",
    "units_sold_after",
    "revenue_after",
    "revenue_change",
    "revenue_change_percent",
    "units_change",
    "units_change_percent",
    "outcome_score",
    "outcome_label",
    "original_confidence",
    "price_applied_at",
    "measurement_window_hours",
    "measured_at",
    "created_at",
}


# ---------------------------------------------------------------------------
# SQLite stand-ins for what the models get from Postgres
# (as in tests/test_auto_approval_failed_push.py)
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    # A column declared UUID has NUMERIC affinity in SQLite: text keeps the hex characters.
    return "CHAR(32)"


class _TimestampTZ(SQLITE_DATETIME):
    """DateTime(timezone=True) the way Postgres timestamptz behaves: store UTC, return aware UTC."""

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
# The application, on the real settings
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: everything is loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: everything is loaded on the real core.logging."""


_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module")
def app():
    """The outcome routes and schemas on freshly imported application modules; the set-aside
    copies are put back afterwards."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost. Not here.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            rate_limit = importlib.import_module("core.rate_limit")
        spec = importlib.util.spec_from_file_location(OUTCOMES_MODULE, OUTCOMES_FILE)
        outcomes = importlib.util.module_from_spec(spec)
        sys.modules[OUTCOMES_MODULE] = outcomes
        spec.loader.exec_module(outcomes)
        yield SimpleNamespace(
            rate_limit=rate_limit,
            deps=importlib.import_module("core.deps"),
            session=importlib.import_module("db.session"),
            outcomes=outcomes,
            schemas=importlib.import_module("schemas.pricing"),
        )
    finally:
        sys.modules.pop(OUTCOMES_MODULE, None)
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def api(app, session_factory):
    """The outcome routes at /api/v1/outcomes on the test database; set .user_id to sign in."""
    signed_in = SimpleNamespace(user_id=None, client=None)

    async def request_session():
        async with session_factory() as session:
            yield session

    async def current_user(db: AsyncSession = Depends(app.session.get_session)):
        return await db.get(User, signed_in.user_id)

    application = FastAPI()
    application.state.limiter = app.rate_limit.limiter
    application.add_exception_handler(RateLimitExceeded, app.rate_limit.rate_limit_exceeded_handler)
    application.include_router(app.outcomes.router, prefix="/api/v1/outcomes")
    application.dependency_overrides[app.session.get_session] = request_session
    application.dependency_overrides[app.deps.get_current_user] = current_user
    app.rate_limit.limiter.reset()
    transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.actualprice.test") as client:
        signed_in.client = client
        yield signed_in
    app.rate_limit.limiter.reset()


# ---------------------------------------------------------------------------
# An outcome with every field set
# ---------------------------------------------------------------------------

NOW = datetime.now(UTC).replace(microsecond=0)
APPLIED_AT = NOW - timedelta(days=31)


def every_field() -> dict:
    """A value for every column but the ids, none of them the model's default."""
    return {
        "rule_type": "competitor_match",
        "recommendation_source": "full_pipeline",
        "price_before": Decimal("40.00"),
        "price_after": Decimal("36.00"),
        "price_change_percent": Decimal("-10.00"),
        "sales_count_before": 12,
        "units_sold_before": 30,
        "revenue_before": Decimal("1200.00"),
        "avg_daily_sales_before": Decimal("4.29"),
        "sales_count_after": 15,
        "units_sold_after": 41,
        "revenue_after": Decimal("1476.00"),
        "avg_daily_sales_after": Decimal("5.86"),
        "revenue_change": Decimal("276.00"),
        "revenue_change_percent": Decimal("23.00"),
        "units_change": 11,
        "units_change_percent": Decimal("36.67"),
        "outcome_score": Decimal("0.82"),
        "outcome_label": OutcomeLabel.POSITIVE,
        "original_confidence": Decimal("0.75"),
        "confidence_elasticity": 0.7,
        "confidence_position": 0.8,
        "confidence_urgency": 0.6,
        "confidence_data_quality": 0.9,
        "elasticity_estimate": -1.4,
        "urgency_score": 0.55,
        "sentiment_score": 0.25,
        "competitive_position_index": 0.65,
        "competitor_count": 4,
        "data_completeness": 0.85,
        "merchant_decision": "modified",
        "actual_price_set": Decimal("36.50"),
        "merchant_modification_percent": 1.39,
        "decided_at": APPLIED_AT - timedelta(hours=1),
        "revenue_7d_after": Decimal("700.00"),
        "revenue_14d_after": Decimal("1400.00"),
        "revenue_30d_after": Decimal("3100.00"),
        "units_7d_after": 19,
        "units_14d_after": 39,
        "units_30d_after": 86,
        "revenue_lift_7d": 0.12,
        "revenue_lift_14d": 0.15,
        "revenue_lift_30d": 0.18,
        "margin_before": Decimal("0.350"),
        "margin_7d_after": Decimal("0.310"),
        "margin_30d_after": Decimal("0.320"),
        "margin_delta": -0.03,
        "scout_evidence": {"competitor_count": 4, "data_gaps": []},
        "analyst_evidence": {"urgency_score": 0.55},
        "strategist_evidence": {"recommended_direction": "decrease"},
        "product_category": "pantry",
        "store_platform": "shopify",
        "measurement_status": "measured_30d",
        "price_applied_at": APPLIED_AT,
        "measurement_window_hours": 72,
        "measured_at": NOW - timedelta(hours=1),
        "created_at": APPLIED_AT,
    }


async def seed(session_factory) -> SimpleNamespace:
    """A merchant's product, an applied recommendation and its outcome with every field set."""
    user = User(id=uuid4(), email=f"{uuid4().hex[:12]}@example.com", hashed_password="x", is_active=True)
    product = Product(
        id=uuid4(),
        user_id=user.id,
        name="Flour",
        sku="FLOUR",
        base_price=Decimal("40.00"),
        current_price=Decimal("36.50"),
        created_at=APPLIED_AT,
        updated_at=APPLIED_AT,
    )
    recommendation = PriceRecommendation(
        id=uuid4(),
        user_id=user.id,
        product_id=product.id,
        current_price=Decimal("40.00"),
        recommended_price=Decimal("36.00"),
        change_percent=Decimal("-10.00"),
        confidence_score=Decimal("0.75"),
        reasoning="Competitors lowered their prices.",
        status=RecommendationStatus.APPLIED,
        requires_approval=True,
        valid_until=APPLIED_AT + timedelta(days=1),
        created_at=APPLIED_AT - timedelta(hours=2),
    )
    outcome = RecommendationOutcome(
        id=uuid4(),
        user_id=user.id,
        recommendation_id=recommendation.id,
        product_id=product.id,
        rule_id=None,
        **every_field(),
    )
    async with session_factory() as db:
        for row in (user, product, recommendation, outcome):
            db.add(row)
            await db.flush()
        await db.commit()
    return SimpleNamespace(user_id=user.id, outcome_id=outcome.id)


async def stored(session_factory, outcome_id) -> dict:
    """Every column of the stored outcome, as the database gives it back."""
    async with session_factory() as db:
        outcome = await db.get(RecommendationOutcome, outcome_id)
        return {column: getattr(outcome, column) for column in COLUMNS}


def assert_sends_the_outcome(body: dict, expected: dict) -> None:
    """Every column is in the response, with its stored value (JSON: decimals as strings)."""
    assert FIELDS_BEFORE <= set(body), sorted(FIELDS_BEFORE - set(body))
    assert COLUMNS <= set(body), sorted(COLUMNS - set(body))
    for name, value in expected.items():
        sent = body[name]
        if value is None:
            assert sent is None, name
        elif isinstance(value, Decimal):
            assert isinstance(sent, str) and Decimal(sent) == value, (name, sent, value)
        elif isinstance(value, UUID):
            assert UUID(sent) == value, name
        elif isinstance(value, datetime):
            assert datetime.fromisoformat(sent) == value, (name, sent, value)
        else:
            assert sent == value, (name, sent, value)


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_the_outcome_detail_sends_every_field_of_the_stored_outcome(api, session_factory):
    seeded = await seed(session_factory)
    api.user_id = seeded.user_id

    response = await api.client.get(f"/api/v1/outcomes/{seeded.outcome_id}")

    assert response.status_code == 200, response.text
    assert_sends_the_outcome(response.json(), await stored(session_factory, seeded.outcome_id))


async def test_the_outcome_list_sends_every_field_of_the_stored_outcomes(api, session_factory):
    seeded = await seed(session_factory)
    api.user_id = seeded.user_id

    response = await api.client.get("/api/v1/outcomes/", params={"days": 60})

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["total"], len(body["items"])) == (1, 1)
    assert_sends_the_outcome(body["items"][0], await stored(session_factory, seeded.outcome_id))


async def seed_outcomes_of_two_rules(session_factory) -> SimpleNamespace:
    """One merchant's product with three applied recommendations and their outcomes: one
    triggered by rule A, one by rule B, one by no rule (OutcomeService copies the
    recommendation's triggered_rule_id into the outcome's rule_id)."""
    user = User(id=uuid4(), email=f"{uuid4().hex[:12]}@example.com", hashed_password="x", is_active=True)
    product = Product(
        id=uuid4(),
        user_id=user.id,
        name="Flour",
        sku="FLOUR",
        base_price=Decimal("40.00"),
        current_price=Decimal("36.50"),
        created_at=APPLIED_AT,
        updated_at=APPLIED_AT,
    )
    rules = [
        PricingRule(
            id=uuid4(),
            user_id=user.id,
            product_id=product.id,
            name=f"Rule {name}",
            rule_type=RuleType.COMPETITOR_RELATIVE,
            action=RuleAction.DECREASE_PERCENT,
            action_value=Decimal("2.00"),
            created_at=APPLIED_AT - timedelta(days=1),
        )
        for name in ("A", "B")
    ]
    rows: list = [user, product, *rules]
    outcome_ids = []
    for rule_id in (rules[0].id, rules[1].id, None):
        recommendation = PriceRecommendation(
            id=uuid4(),
            user_id=user.id,
            product_id=product.id,
            triggered_rule_id=rule_id,
            current_price=Decimal("40.00"),
            recommended_price=Decimal("36.00"),
            change_percent=Decimal("-10.00"),
            confidence_score=Decimal("0.75"),
            reasoning="Competitors lowered their prices.",
            status=RecommendationStatus.APPLIED,
            requires_approval=True,
            valid_until=APPLIED_AT + timedelta(days=1),
            created_at=APPLIED_AT - timedelta(hours=2),
        )
        outcome = RecommendationOutcome(
            id=uuid4(),
            user_id=user.id,
            recommendation_id=recommendation.id,
            product_id=product.id,
            rule_id=rule_id,
            **every_field(),
        )
        rows += [recommendation, outcome]
        outcome_ids.append(outcome.id)
    async with session_factory() as db:
        for row in rows:
            db.add(row)
            await db.flush()
        await db.commit()
    return SimpleNamespace(user_id=user.id, rule_ids=[rule.id for rule in rules], outcome_ids=outcome_ids)


async def test_the_outcome_list_filtered_by_a_rule_lists_that_rules_outcomes(api, session_factory):
    """
    ?rule_id= filtered on PriceRecommendation.rule_id, which the recommendation does not have
    (its rule is triggered_rule_id): every such request answered 500 (found 2026-12-11 by the
    round-2b verifier of area push; outcomesApi.list passes rule_id through since BUG-478's
    frontend half). It filters on the outcome's own rule_id now, as OutcomeService does.
    """
    seeded = await seed_outcomes_of_two_rules(session_factory)
    api.user_id = seeded.user_id

    response = await api.client.get("/api/v1/outcomes/", params={"days": 60, "rule_id": str(seeded.rule_ids[0])})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 1
    assert [(item["id"], item["rule_id"]) for item in body["items"]] == [
        (str(seeded.outcome_ids[0]), str(seeded.rule_ids[0]))
    ]

    unfiltered = await api.client.get("/api/v1/outcomes/", params={"days": 60})

    assert unfiltered.status_code == 200, unfiltered.text
    assert unfiltered.json()["total"] == 3


def test_an_outcome_without_the_new_fields_still_validates_with_the_models_defaults(app):
    """Built from the fields it had: what code that builds an OutcomeResponse by hand passes."""
    values = {
        "id": uuid4(),
        "user_id": uuid4(),
        "recommendation_id": uuid4(),
        "product_id": uuid4(),
        "rule_id": None,
        "rule_type": None,
        "price_before": Decimal("40.00"),
        "price_after": Decimal("36.00"),
        "price_change_percent": Decimal("-10.00"),
        "sales_count_before": 0,
        "units_sold_before": 0,
        "revenue_before": Decimal("0"),
        "sales_count_after": 0,
        "units_sold_after": 0,
        "revenue_after": Decimal("0"),
        "revenue_change": Decimal("0"),
        "revenue_change_percent": None,
        "units_change": 0,
        "units_change_percent": None,
        "outcome_score": Decimal("0"),
        "outcome_label": OutcomeLabel.INCONCLUSIVE,
        "original_confidence": Decimal("0.75"),
        "price_applied_at": APPLIED_AT,
        "measurement_window_hours": 48,
        "measured_at": NOW,
        "created_at": NOW,
    }

    response = app.schemas.OutcomeResponse(**values).model_dump()

    assert {name: response[name] for name in values} == values
    defaults = {name: response[name] for name in set(response) - set(values)}
    assert defaults == {
        "recommendation_source": "rule_based",
        "avg_daily_sales_before": Decimal("0"),
        "avg_daily_sales_after": Decimal("0"),
        "merchant_decision": "accepted",
        "measurement_status": "awaiting_decision",
        "currency": None,
        **{
            name: None
            for name in COLUMNS - set(values)
            if name
            not in {
                "recommendation_source",
                "avg_daily_sales_before",
                "avg_daily_sales_after",
                "merchant_decision",
                "measurement_status",
            }
        },
    }
