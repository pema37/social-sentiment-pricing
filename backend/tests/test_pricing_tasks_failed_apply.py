"""
The pricing batch tasks after a failed price apply (fixed 2026-12-10).

A failed push makes ApprovalService.apply_price roll the session back (and so does a
failed auto-apply inside RecommendationService.generate_recommendation). A rollback
expires every instance loaded in the session, and reading an attribute of an expired
instance outside the session's own calls raises (MissingGreenlet):

  * _apply_stuck_recommendations read rec.id in its except branch: the first failed push
    raised there and ended the batch; no later recommendation was tried.
  * _generate_all_recommendations read the product and the returned recommendation after
    generate_recommendation, then product.id in its except branch: the same.
  * _generate_recommendation_for_product read them too, and reported the error instead
    of the recommendation it had just stored.

They now work from plain values read up front, load again by id what they need, roll
back after a failed item, and refresh before reading.

Since 2026-12-11 (round 2b, pricing-r3-7) _apply_stuck_recommendations applies through
apply_price(..., automatic=True), with the automatic checks (the products here are opted
in to Auto-Pricing and their owner's settings allow the change), first gives back the
expired claims (recover_expired_claims), and reports an unexpected error by its type, not
its text. More in tests/test_r2b_apply_stuck_task.py.

On a real AsyncSession (SQLite in memory, aiosqlite), configured like the tasks' own
(expire_on_commit=False). The services are stand-ins that end the way the real ones do
(a real rollback), except in the test that runs the real ApprovalService with a push that
fails. Nothing leaves the process.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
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
from sqlmodel import SQLModel, select

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.competitor_product import CompetitorProduct
from models.integration import Integration, ProductIntegrationLink
from models.price_history import PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.user import User

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

# The tables the tasks and the price-apply path read or write, and those their foreign keys point at.
TABLES = (
    User,
    Product,
    CompetitorProduct,
    PricingRule,
    PricingSettings,
    PriceRecommendation,
    PriceHistory,
    Integration,
    ProductIntegrationLink,
    RecommendationOutcome,
)


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    """SQLite has no JSONB; its JSON type stores the same documents."""
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    """Uuids in a text column (a column declared UUID has NUMERIC affinity in SQLite)."""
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
    """Once this file has run, unload the core/services modules its tests imported.

    pricing_tasks and the services it imports are imported here under conftest's mocked
    core.config; left in sys.modules, those copies would reach the next test file. models.*
    stay loaded: importing a SQLModel table module twice redefines its table.
    """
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
    """Sessions on a fresh in-memory database, configured like the tasks' (expire_on_commit=False)."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[model.__table__ for model in TABLES])
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def pricing_tasks(sessions, monkeypatch):
    module = importlib.import_module("workers.tasks.pricing_tasks")
    monkeypatch.setattr(module, "get_task_session_maker", lambda: sessions)
    return module


NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


async def an_owner(sessions):
    """An owner whose pricing settings let a +10 % change at 0.90 confidence apply
    automatically (the stuck recommendations below), as the automatic checks read them."""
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
        db.add(
            PricingSettings(
                user_id=user.id,
                auto_approve_enabled=True,
                auto_approve_min_confidence=Decimal("0.70"),
                auto_approve_max_increase=Decimal("25.00"),
                auto_approve_max_decrease=Decimal("10.00"),
                max_auto_changes_per_day=0,
                # No blackout hours: 0-0 is an empty window (start <= hour < end never holds). None does
                # not do: the ORM leaves a None out of the INSERT, so the column defaults (0-6 UTC) apply
                # and every automatic apply between 00:00 and 06:00 UTC is refused.
                blackout_hours_start=0,
                blackout_hours_end=0,
                require_approval_above_price=None,
            )
        )
        await db.commit()
        return user.id


async def test_the_owners_settings_hold_no_automatic_change_back_at_any_hour(sessions):
    """Seeded with blackout hours None, the settings were stored with the column defaults
    (0-6 UTC): the ORM leaves a None out of the INSERT. The automatic apply of the real-service
    test below was then refused between 00:00 and 06:00 UTC, and it failed (round 2b fix pass)."""
    settings_module = importlib.import_module("services.pricing.settings_service")
    owner_id = await an_owner(sessions)
    async with sessions() as db:
        query = select(PricingSettings).where(PricingSettings.user_id == owner_id)
        stored_settings = (await db.execute(query)).scalars().one()

    blackout_hours = []
    for hour in range(24):  # SettingsService's clock set to each hour of a day in turn
        moment = datetime(2026, 12, 11, hour, 30, tzinfo=UTC)
        with patch.object(settings_module, "datetime", SimpleNamespace(now=lambda tz=None, moment=moment: moment)):
            if settings_module.SettingsService(None)._is_blackout_period(stored_settings):
                blackout_hours.append(hour)
    assert blackout_hours == []


async def products(sessions, owner_id, *names):
    """Active products of `owner_id`, at 49.99, opted in to Auto-Pricing, stored in this
    order; their ids."""
    async with sessions() as db:
        rows = [
            Product(
                id=uuid4(),
                user_id=owner_id,
                name=name,
                sku=f"SKU-{uuid4().hex[:8]}",
                current_price=Decimal("49.99"),
                cost=Decimal("15.00"),
                auto_pricing_enabled=True,
                created_at=NOW,
                updated_at=NOW,
            )
            for name in names
        ]
        for row in rows:
            db.add(row)
            await db.flush()
        await db.commit()
        return [row.id for row in rows]


async def stuck_recommendation(sessions, owner_id, product_id):
    """A recommendation left AUTO_APPROVED, never applied; its id."""
    async with sessions() as db:
        recommendation = PriceRecommendation(
            id=uuid4(),
            user_id=owner_id,
            product_id=product_id,
            current_price=Decimal("49.99"),
            recommended_price=Decimal("54.99"),
            change_percent=Decimal("10.00"),
            confidence_score=Decimal("0.90"),
            reasoning="Competitors raised their prices.",
            status=RecommendationStatus.AUTO_APPROVED,
            valid_until=datetime.now(UTC) + timedelta(days=1),
            created_at=NOW,
        )
        db.add(recommendation)
        await db.commit()
        return recommendation.id


async def stored(sessions, model, ident):
    async with sessions() as db:
        return await db.get(model, ident)


# =====================================================================
# _apply_stuck_recommendations
# =====================================================================


class ApplyingApprovalService:
    """
    ApprovalService.apply_price as the real one goes: the product's new price is written,
    then a push to a store that fails rolls the session back and raises; one that succeeds
    marks the recommendation applied and commits.
    """

    failing_products: set = set()

    def __init__(self, db):
        self.db = db

    async def recover_expired_claims(self):
        return 0

    async def apply_price(self, recommendation_id, user_id, *, automatic=False):
        assert automatic, "the stuck task applies as an automatic apply"
        recommendation = await self.db.get(PriceRecommendation, recommendation_id)
        assert recommendation.user_id == user_id
        product = await self.db.get(Product, recommendation.product_id)
        product.current_price = recommendation.recommended_price
        await self.db.flush()
        if recommendation.product_id in self.failing_products:
            await self.db.rollback()
            raise RuntimeError("The store did not accept the price")
        recommendation.status = RecommendationStatus.APPLIED
        recommendation.applied_at = datetime.now(UTC)
        await self.db.commit()
        return recommendation


class TestApplyStuckRecommendations:
    async def test_a_failed_push_does_not_end_the_batch(self, pricing_tasks, sessions, monkeypatch):
        owner = await an_owner(sessions)
        unreachable, reachable = await products(sessions, owner, "Serum (store down)", "Serum")
        failing = await stuck_recommendation(sessions, owner, unreachable)
        applying = await stuck_recommendation(sessions, owner, reachable)
        monkeypatch.setattr(ApplyingApprovalService, "failing_products", {unreachable})
        monkeypatch.setattr(pricing_tasks, "ApprovalService", ApplyingApprovalService)

        result = await pricing_tasks._apply_stuck_recommendations()

        assert (result["found"], result["applied"], result["failed"]) == (2, 1, 1)
        # An unexpected error is reported by its type, its text logged (2026-12-11).
        assert result["errors"] == [{"id": str(failing), "error": "Unexpected error (RuntimeError)"}]
        assert (await stored(sessions, PriceRecommendation, failing)).status == RecommendationStatus.AUTO_APPROVED
        assert (await stored(sessions, PriceRecommendation, applying)).status == RecommendationStatus.APPLIED
        assert (await stored(sessions, Product, unreachable)).current_price == Decimal("49.99")
        assert (await stored(sessions, Product, reachable)).current_price == Decimal("54.99")

    async def test_a_failed_push_after_an_applied_one_does_not_end_the_batch(
        self, pricing_tasks, sessions, monkeypatch
    ):
        owner = await an_owner(sessions)
        reachable, unreachable, other = await products(sessions, owner, "Serum", "Serum (store down)", "Toner")
        applying = await stuck_recommendation(sessions, owner, reachable)
        failing = await stuck_recommendation(sessions, owner, unreachable)
        last = await stuck_recommendation(sessions, owner, other)
        monkeypatch.setattr(ApplyingApprovalService, "failing_products", {unreachable})
        monkeypatch.setattr(pricing_tasks, "ApprovalService", ApplyingApprovalService)

        result = await pricing_tasks._apply_stuck_recommendations()

        assert (result["found"], result["applied"], result["failed"]) == (3, 2, 1)
        assert [error["id"] for error in result["errors"]] == [str(failing)]
        for recommendation_id in (applying, last):
            assert (
                await stored(sessions, PriceRecommendation, recommendation_id)
            ).status == RecommendationStatus.APPLIED

    async def test_with_the_real_approval_service_every_failed_push_is_reported(self, pricing_tasks, sessions):
        owner = await an_owner(sessions)
        first_product, second_product = await products(sessions, owner, "Serum 30ml", "Serum 50ml")
        first = await stuck_recommendation(sessions, owner, first_product)
        second = await stuck_recommendation(sessions, owner, second_product)
        failed_push = {
            "success": False,
            "error": "Could not reach the store",
            "error_code": "PLATFORM_PUSH_FAILED",
        }

        with patch(
            "services.pricing.ecommerce_push_service.EcommercePushService.push_price",
            autospec=True,
            return_value=failed_push,
        ) as push:
            result = await pricing_tasks._apply_stuck_recommendations()

        assert push.call_count == 2  # the second one was tried too
        assert (result["found"], result["applied"], result["failed"]) == (2, 0, 2)
        assert sorted(error["id"] for error in result["errors"]) == sorted([str(first), str(second)])
        assert {error["error"] for error in result["errors"]} == {"PLATFORM_PUSH_FAILED"}
        for product_id in (first_product, second_product):
            assert (await stored(sessions, Product, product_id)).current_price == Decimal("49.99")
        # An automatic apply that failed goes back to the merchant (2026-12-11).
        for recommendation_id in (first, second):
            recommendation = await stored(sessions, PriceRecommendation, recommendation_id)
            assert (recommendation.status, recommendation.applied_at) == (RecommendationStatus.PENDING, None)


# =====================================================================
# _generate_all_recommendations / _generate_recommendation_for_product
# =====================================================================


class GeneratingRecommendationService:
    """
    RecommendationService.generate_recommendation as the real one ends when its auto-apply
    fails: the recommendation is committed, then the failed push rolls the session back,
    and the recommendation, now expired, is returned. (The rollback has to undo something:
    right after a commit there is no transaction, and rollback() expires nothing.)
    """

    failing_products: set = set()
    seen: list = []

    def __init__(self, db):
        self.db = db

    async def generate_recommendation(self, product, user_id):
        self.seen.append((product.name, user_id))  # reads the product: it must be loaded
        recommendation = PriceRecommendation(
            id=uuid4(),
            user_id=user_id,
            product_id=product.id,
            current_price=product.current_price,
            recommended_price=Decimal("54.99"),
            change_percent=Decimal("10.00"),
            confidence_score=Decimal("0.90"),
            reasoning="Demand is up.",
            status=RecommendationStatus.AUTO_APPROVED,
            valid_until=datetime.now(UTC) + timedelta(days=1),
            created_at=NOW,
        )
        self.db.add(recommendation)
        await self.db.commit()
        if product.id in self.failing_products:
            # The auto-apply, as apply_price does it: the product's new price is written,
            # the push fails, and the session is rolled back.
            product.current_price = recommendation.recommended_price
            await self.db.flush()
            await self.db.rollback()
        return recommendation

    async def expire_old_recommendations(self):
        return 0


class NoAutoApprovals:
    def __init__(self, db):
        self.db = db

    async def process_auto_approvals(self, user_id):
        return []


@pytest.fixture
def generating(pricing_tasks, monkeypatch):
    """The stand-in services in place; set GeneratingRecommendationService.failing_products in the test."""
    monkeypatch.setattr(GeneratingRecommendationService, "seen", [])
    monkeypatch.setattr(GeneratingRecommendationService, "failing_products", set())
    monkeypatch.setattr(pricing_tasks, "RecommendationService", GeneratingRecommendationService)
    monkeypatch.setattr(pricing_tasks, "ApprovalService", NoAutoApprovals)
    return GeneratingRecommendationService


async def a_rule_for_every_product(sessions, owner_id):
    async with sessions() as db:
        db.add(
            PricingRule(
                id=uuid4(),
                user_id=owner_id,
                name="Follow sentiment",
                rule_type=RuleType.SENTIMENT_THRESHOLD,
                action=RuleAction.INCREASE_PERCENT,
                action_value=Decimal("5.00"),
                applies_to_all_products=True,
                is_active=True,
                created_at=NOW,
            )
        )
        await db.commit()


class TestGenerateRecommendations:
    async def test_a_failed_auto_apply_does_not_end_the_batch(self, pricing_tasks, sessions, generating):
        owner = await an_owner(sessions)
        await a_rule_for_every_product(sessions, owner)
        first, _second = await products(sessions, owner, "Serum 30ml", "Serum 50ml")
        generating.failing_products = {first}

        result = await pricing_tasks._generate_all_recommendations()

        assert result["products_checked"] == 2
        assert result["recommendations_created"] == 2
        assert result["errors"] == 0
        assert sorted(name for name, _ in generating.seen) == ["Serum 30ml", "Serum 50ml"]
        assert {owner_id for _, owner_id in generating.seen} == {owner}

    async def test_a_product_is_chosen_by_its_owners_rules_only(self, pricing_tasks, sessions, generating):
        with_a_rule_for_all, with_a_rule_for_one = await an_owner(sessions), await an_owner(sessions)
        await a_rule_for_every_product(sessions, with_a_rule_for_all)
        await products(sessions, with_a_rule_for_all, "Serum 30ml", "Serum 50ml")
        soap, _shampoo = await products(sessions, with_a_rule_for_one, "Soap", "Shampoo")
        async with sessions() as db:
            db.add(
                PricingRule(
                    id=uuid4(),
                    user_id=with_a_rule_for_one,
                    name="Follow sentiment",
                    rule_type=RuleType.SENTIMENT_THRESHOLD,
                    action=RuleAction.INCREASE_PERCENT,
                    action_value=Decimal("5.00"),
                    applies_to_all_products=False,
                    applies_to_products=[str(soap)],
                    is_active=True,
                    created_at=NOW,
                )
            )
            await db.commit()

        result = await pricing_tasks._generate_all_recommendations()

        assert result["products_checked"] == 3
        assert set(generating.seen) == {
            ("Serum 30ml", with_a_rule_for_all),
            ("Serum 50ml", with_a_rule_for_all),
            ("Soap", with_a_rule_for_one),
        }

    async def test_one_product_after_a_failed_auto_apply_is_reported_with_its_prices(
        self, pricing_tasks, sessions, generating
    ):
        owner = await an_owner(sessions)
        (product_id,) = await products(sessions, owner, "Serum 30ml")
        generating.failing_products = {product_id}

        result = await pricing_tasks._generate_recommendation_for_product(str(product_id), str(owner))

        assert result["success"] is True
        assert Decimal(result["current_price"]) == Decimal("49.99")
        assert Decimal(result["recommended_price"]) == Decimal("54.99")
        assert Decimal(result["change_percent"]) == Decimal("10")


# =====================================================================
# _check_competitor_prices
# =====================================================================


async def test_the_competitor_check_can_be_ended_between_two_products(pricing_tasks, sessions, monkeypatch):
    """Queueing a job never waits. Without a wait of its own, a run of many thousands could be ended
    only by the hard time limit, which kills the worker's process (2026-12-24)."""
    owner = await an_owner(sessions)
    async with sessions() as db:
        for product_id in await products(sessions, owner, "Serum 30ml", "Serum 50ml", "Soap"):
            db.add(
                CompetitorProduct(
                    id=uuid4(),
                    product_id=product_id,
                    competitor_id=uuid4(),
                    competitor_product_name="Theirs",
                    competitor_product_url="https://competitor.example/theirs",
                    current_price=Decimal("80.00"),
                    is_active=True,
                )
            )
        await db.commit()
    queued = []

    def delay(product_id, user_id):
        queued.append(product_id)
        check.cancel()  # what run_async does at the soft time limit

    monkeypatch.setattr(pricing_tasks, "generate_recommendation_for_product", SimpleNamespace(delay=delay))
    check = asyncio.create_task(pricing_tasks._check_competitor_prices())
    with pytest.raises(asyncio.CancelledError):
        await check

    assert len(queued) == 1
