"""
apply-b (2026-12-16): what the pricing tasks return and log when a recommendation cannot be
generated.

workers/tasks/pricing_tasks.py _generate_recommendation_for_product (the task
generate_recommendation_for_product, queued by check_competitor_prices) returned
{"error": str(e)} as its Celery task result, which a task-status answer can show, and logged
the error's text. An exception's text can carry SQL and its parameters, a store's answer or a
token. The result is now a fixed text and the error's type, and the log line carries the type
only. The hourly generation logged the text of the same errors (a product's generation, a
merchant's automatic applies): the type only now too. The module's other
results carry counts, error codes and exception types only (checked in
tests/test_pricing_tasks_failed_apply.py and tests/test_r2b_apply_stuck_task.py).

On a real AsyncSession (SQLite in memory, aiosqlite); the services are stand-ins that raise.
Nothing leaves the process.
"""

from __future__ import annotations

import importlib
import logging
import sys
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import DateTime
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.price_recommendation import PriceRecommendation
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.pricing_settings import PricingSettings
from models.product import Product
from models.user import User
from tests.hourly_run import run_hourly

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

TABLES = (User, Product, PricingRule, PricingSettings, PriceRecommendation)

# What no task result and no log line may carry: the text of the exceptions raised below.
SECRET = "postgresql://app:s3cret@db.internal/ssp [parameters: {'access_token': 'shpua_123'}]"

GENERATION_FAILED = "Could not generate a recommendation for this product."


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


@pytest.fixture(scope="module", autouse=True)
def unload_modules_imported_by_tests():
    """Once this file has run, unload the core/services modules its tests imported (under
    conftest's mocked core.config). models.* stay loaded: importing a SQLModel table module
    twice redefines its table."""
    loaded_before = set(sys.modules)
    yield
    for name in set(sys.modules) - loaded_before:
        if name.partition(".")[0] not in ("core", "services"):
            continue
        module = sys.modules.pop(name)
        parent_name, _, attribute = name.rpartition(".")
        if getattr(sys.modules.get(parent_name), attribute, None) is module:
            delattr(sys.modules[parent_name], attribute)


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[model.__table__ for model in TABLES])
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def pricing_tasks(sessions, mock_core_config, monkeypatch):
    """workers.tasks.pricing_tasks on the test database, its log lines in caplog (core.logging
    is a stand-in in the tests, so the module's own logger may be one)."""
    mock_core_config.settings.REDIS_URL = "redis://localhost:6379/15"  # if this imports celery_app first
    module = importlib.import_module("workers.tasks.pricing_tasks")
    monkeypatch.setattr(module, "get_task_session_maker", lambda: sessions)
    monkeypatch.setattr(module, "logger", logging.getLogger("tests.apply_b.pricing_tasks"))
    return module


class FailingRecommendationService:
    """RecommendationService whose generation raises an error with a text no one may see."""

    def __init__(self, db):
        self.db = db

    async def generate_recommendation(self, product, user_id, requested_by_merchant=False):
        raise RuntimeError(SECRET)

    async def expire_old_recommendations(self):
        return 0


class FailingApprovalService:
    """ApprovalService whose batch of automatic applies raises."""

    def __init__(self, db):
        self.db = db

    async def process_auto_approvals(self, user_id, keep_going, begin_at):
        raise RuntimeError(SECRET)


async def a_product_with_a_rule(sessions):
    """An owner, an active product at 49.99 and an active rule for every product; their ids."""
    now = datetime.now(UTC)
    async with sessions() as db:
        user = User(
            id=uuid4(),
            email=f"owner-{uuid4().hex[:8]}@example.com",
            username=f"owner-{uuid4().hex[:8]}",
            hashed_password="x",
            is_active=True,
        )
        db.add(user)
        await db.flush()
        product = Product(
            id=uuid4(),
            user_id=user.id,
            name="Serum",
            sku=f"SKU-{uuid4().hex[:8]}",
            current_price=Decimal("49.99"),
            created_at=now,
            updated_at=now,
        )
        db.add(product)
        await db.flush()
        db.add(
            PricingRule(
                id=uuid4(),
                user_id=user.id,
                name="Follow sentiment",
                rule_type=RuleType.SENTIMENT_THRESHOLD,
                action=RuleAction.INCREASE_PERCENT,
                action_value=Decimal("5.00"),
                applies_to_all_products=True,
                is_active=True,
                created_at=now,
            )
        )
        await db.commit()
        return user.id, product.id


async def test_a_failed_generation_returns_a_fixed_text_and_the_errors_type(
    pricing_tasks, sessions, monkeypatch, caplog
):
    owner_id, product_id = await a_product_with_a_rule(sessions)
    monkeypatch.setattr(pricing_tasks, "RecommendationService", FailingRecommendationService)

    with caplog.at_level(logging.INFO, logger="tests.apply_b.pricing_tasks"):
        result = await pricing_tasks._generate_recommendation_for_product(str(product_id), str(owner_id))

    assert result == {"success": False, "error": GENERATION_FAILED, "error_type": "RuntimeError"}
    assert "RuntimeError" in caplog.text
    assert "s3cret" not in caplog.text and "shpua_123" not in caplog.text


async def test_a_product_that_gets_no_recommendation_is_no_failure(pricing_tasks, sessions, monkeypatch):
    """The text covers a rule that matched and gave no price as well."""

    class NothingToRecommend(FailingRecommendationService):
        async def generate_recommendation(self, product, user_id, requested_by_merchant=False):
            return None

    owner_id, product_id = await a_product_with_a_rule(sessions)
    monkeypatch.setattr(pricing_tasks, "RecommendationService", NothingToRecommend)

    result = await pricing_tasks._generate_recommendation_for_product(str(product_id), str(owner_id))

    message = "No rule gave a price or no price change needed"
    assert result == {"success": True, "recommendation_id": None, "message": message}


async def test_a_product_that_is_gone_is_reported_with_a_fixed_text(pricing_tasks, sessions):
    result = await pricing_tasks._generate_recommendation_for_product(str(uuid4()), str(uuid4()))

    assert result == {"error": "Product not found"}


async def test_the_hourly_generation_logs_a_failure_by_its_type_only(pricing_tasks, sessions, monkeypatch, caplog):
    """A product whose generation fails, then a merchant whose automatic applies fail."""
    await a_product_with_a_rule(sessions)
    monkeypatch.setattr(pricing_tasks, "RecommendationService", FailingRecommendationService)
    monkeypatch.setattr(pricing_tasks, "ApprovalService", FailingApprovalService)

    with caplog.at_level(logging.INFO, logger="tests.apply_b.pricing_tasks"):
        result = await run_hourly(pricing_tasks)

    assert (result["products_checked"], result["recommendations_created"], result["errors"]) == (1, 0, 1)
    assert caplog.text.count("RuntimeError") == 2
    assert "s3cret" not in caplog.text and "shpua_123" not in caplog.text
