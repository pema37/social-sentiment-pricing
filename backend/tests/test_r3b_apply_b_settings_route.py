"""
apply-b (2026-12-16): the pricing routes after round 3b's apply-b step.

  review F-M2  PATCH /pricing/settings ran ApprovalService.process_auto_approvals() once the
               settings were saved: every pending recommendation that passed the new thresholds
               was pushed to the store while the page said "Settings saved successfully".
               Decided: saving settings changes the settings and nothing else. What the hourly
               job applies afterwards, and for which merchants, is tested in
               tests/test_r3b_apply_b_approval_path.py.
  first save   A merchant's first save built PricingSettings(user_id) and set the posted values
               on it. A value posted as null was left out of the INSERT (the ORM leaves out a
               None whose column has a default), so blackout_hours_start/end were stored as the
               column defaults 0 and 6: automatic applies were refused 00:00-06:00 UTC although
               the merchant had cleared the window. The new row is now written first and the
               posted values go out as an UPDATE, which stores NULL. A null for a setting that
               cannot be empty is refused (422) before anything is written: it was stored as the
               default on a first save and failed the commit (500) on a later one.
  review F2    The merchant's Approve is not refused by the daily limit of automatic changes.
  one text     The routes and the failure notes of the automatic applies answer each error code
               with one text (services/pricing/approval_messages.py); an unknown code answers
               with one generic text, never the service's own message.

The pricing route modules are loaded on the real core.config, as in
tests/test_r2b_apply_routes.py (run with test values in the environment and without
backend/.env, as CI does), on a real AsyncSession (in-memory SQLite through aiosqlite). The
store is a stand-in patched onto EcommercePushService._push_to_platform. Nothing leaves the
process.
"""

import contextlib
import importlib
import importlib.machinery
import importlib.util
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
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
from sqlmodel import SQLModel, select

from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.user import User

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

# The first test pays for importing the models, the database layer and the services.
pytestmark = pytest.mark.timeout(180)

PRICING_ROUTES = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "pricing"
# Loaded as this package, without api/v1/routes/__init__.py (which imports every router).
ROUTES_PACKAGE = "r3b_apply_b_tests_pricing_routes"

TABLES = [
    model.__table__
    for model in (
        User,
        Product,
        PricingRule,
        PricingSettings,
        PriceRecommendation,
        PriceHistory,
        Integration,
        ProductIntegrationLink,
        RecommendationOutcome,
    )
]

# The settings the merchant can clear (nullable columns) and those that cannot be empty.
NULLABLE_SETTINGS = (
    "blackout_hours_start",
    "blackout_hours_end",
    "require_approval_above_price",
    "notification_email",
    "notification_slack_webhook",
)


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
    """The pricing routes and services on freshly imported application modules."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    spec = importlib.machinery.ModuleSpec(ROUTES_PACKAGE, None, is_package=True)
    spec.submodule_search_locations = [str(PRICING_ROUTES)]
    sys.modules[ROUTES_PACKAGE] = importlib.util.module_from_spec(spec)
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost: not here.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            rate_limit = importlib.import_module("core.rate_limit")
        approval = importlib.import_module("services.pricing.approval_service")
        yield SimpleNamespace(
            rate_limit=rate_limit,
            deps=importlib.import_module("core.deps"),
            session=importlib.import_module("db.session"),
            websocket=importlib.import_module("core.websocket"),
            helpers=importlib.import_module(f"{ROUTES_PACKAGE}._helpers"),
            approval_routes=importlib.import_module(f"{ROUTES_PACKAGE}._approval_endpoints"),
            settings_routes=importlib.import_module(f"{ROUTES_PACKAGE}.settings"),
            ApprovalService=approval.ApprovalService,
            ApprovalError=approval.ApprovalError,
            settings_service=importlib.import_module("services.pricing.settings_service"),
            ecommerce_push=importlib.import_module("services.pricing.ecommerce_push_service"),
        )
    finally:
        for name in [n for n in sys.modules if n == ROUTES_PACKAGE or n.startswith(ROUTES_PACKAGE + ".")]:
            del sys.modules[name]
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def store(app, monkeypatch):
    """Shopify takes every price (_push_to_platform is a stand-in); .pushed lists the products.
    The volatility check (the confidence calculator's) says "steady": these products have no
    price history."""
    record = SimpleNamespace(pushed=[])

    async def push_to_platform(self, product, link, **kwargs):
        record.pushed.append(product.id)
        return {"platform": "shopify", "success": True, "new_price": float(product.current_price)}

    async def publish(envelope):
        """The realtime events go nowhere."""

    monkeypatch.setattr(app.ApprovalService, "_price_is_volatile", AsyncMock(return_value=False))
    monkeypatch.setattr(app.ApprovalService, "_record_decision", AsyncMock())
    with (
        patch.object(app.ecommerce_push.EcommercePushService, "_push_to_platform", push_to_platform),
        patch.object(app.ecommerce_push, "decrypt_token", return_value="shpua_fake_token"),
        patch.object(app.websocket, "_publish_best_effort", publish),
    ):
        yield record


@pytest_asyncio.fixture
async def api(app, session_factory):
    """The approval and settings routes on the test database; set .user_id to sign in."""
    signed_in = SimpleNamespace(user_id=None, client=None)

    async def request_session():
        async with session_factory() as session:
            yield session

    async def current_user(db: AsyncSession = Depends(app.session.get_session)):
        return await db.get(User, signed_in.user_id)

    application = FastAPI()
    application.state.limiter = app.rate_limit.limiter
    application.add_exception_handler(RateLimitExceeded, app.rate_limit.rate_limit_exceeded_handler)
    for routes in (app.approval_routes, app.settings_routes):
        application.include_router(routes.router, prefix="/api/v1/pricing")
    application.dependency_overrides[app.session.get_session] = request_session
    application.dependency_overrides[app.deps.get_current_user] = current_user
    app.rate_limit.limiter.reset()
    transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.actualprice.test") as client:
        signed_in.client = client
        yield signed_in
    app.rate_limit.limiter.reset()


# ---------------------------------------------------------------------------
# The data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Merchant:
    user_id: UUID
    integration_id: UUID


async def a_merchant(session_factory, **settings) -> Merchant:
    """A merchant with an active Shopify store; with `settings`, a pricing settings row: auto-
    approval on, 0.70 / +5 % / -10 %, no daily limit, no blackout hours (0-0 is an empty
    window), `settings` overriding any of them."""
    now = datetime.now(UTC)
    user = User(
        id=uuid4(),
        email=f"owner-{uuid4().hex[:8]}@example.com",
        username=f"owner-{uuid4().hex[:8]}",
        hashed_password="x",
        is_active=True,
    )
    integration = Integration(
        id=uuid4(),
        user_id=user.id,
        platform=EcommercePlatform.SHOPIFY,
        store_url="test-store.myshopify.com",
        status=IntegrationStatus.ACTIVE,
        access_token_encrypted=b"fake-encrypted-token",
        created_at=now,
        updated_at=now,
    )
    rows = [user, integration]
    if settings:
        row = PricingSettings(
            user_id=user.id,
            auto_approve_enabled=True,
            auto_approve_min_confidence=Decimal("0.70"),
            auto_approve_max_increase=Decimal("5.00"),
            auto_approve_max_decrease=Decimal("10.00"),
            max_auto_changes_per_day=0,
            blackout_hours_start=0,
            blackout_hours_end=0,
            require_approval_above_price=None,
        )
        for name, value in settings.items():
            assert hasattr(row, name), name
            setattr(row, name, value)
        rows.append(row)
    async with session_factory() as db:
        for row in rows:
            db.add(row)
            await db.flush()
        await db.commit()
    return Merchant(user_id=user.id, integration_id=integration.id)


async def a_recommendation(session_factory, merchant: Merchant) -> UUID:
    """A product at 40.00, opted in to Auto-Pricing and linked to the merchant's store, and a
    PENDING recommendation for it: 40.00 -> 39.20 (-2 %) at 0.90 confidence."""
    now = datetime.now(UTC)
    product = Product(
        id=uuid4(),
        user_id=merchant.user_id,
        name="Serum",
        sku=f"SKU-{uuid4().hex[:8]}",
        current_price=Decimal("40.00"),
        auto_pricing_enabled=True,
        created_at=now,
        updated_at=now,
    )
    link = ProductIntegrationLink(
        id=uuid4(),
        product_id=product.id,
        integration_id=merchant.integration_id,
        external_product_id=f"gid://shopify/Product/{uuid4().int % 10**9}",
        external_variant_id=f"gid://shopify/ProductVariant/{uuid4().int % 10**9}",
        external_price=40.00,
        sync_enabled=True,
        created_at=now,
        updated_at=now,
    )
    recommendation = PriceRecommendation(
        id=uuid4(),
        user_id=merchant.user_id,
        product_id=product.id,
        current_price=Decimal("40.00"),
        recommended_price=Decimal("39.20"),
        change_percent=Decimal("-2.00"),
        confidence_score=Decimal("0.90"),
        reasoning="Competitors lowered their prices.",
        status=RecommendationStatus.PENDING,
        requires_approval=True,
        valid_until=now + timedelta(days=1),
        created_at=now,
    )
    async with session_factory() as db:
        for row in (product, link, recommendation):
            db.add(row)
            await db.flush()
        await db.commit()
    return recommendation.id


async def stored_settings(session_factory, merchant: Merchant) -> PricingSettings | None:
    async with session_factory() as db:
        query = select(PricingSettings).where(PricingSettings.user_id == merchant.user_id)
        return (await db.execute(query)).scalars().first()


async def stored_recommendation(session_factory, recommendation_id: UUID) -> SimpleNamespace:
    async with session_factory() as db:
        recommendation = await db.get(PriceRecommendation, recommendation_id)
        product = await db.get(Product, recommendation.product_id)
        return SimpleNamespace(
            status=recommendation.status,
            note=recommendation.rejection_reason,
            price=product.current_price,
        )


def in_blackout_at(app, settings: PricingSettings, hour: int) -> bool:
    """Whether SettingsService holds automatic changes back under `settings`, its clock set to
    `hour`:00 UTC (as the round 2b blackout tests set it)."""
    moment = datetime(2026, 12, 16, hour, 0, tzinfo=UTC)
    with patch.object(app.settings_service, "datetime", SimpleNamespace(now=lambda tz=None: moment)):
        return app.settings_service.SettingsService(None)._is_blackout_period(settings)


# ---------------------------------------------------------------------------
# Saving the settings changes the settings only (review F-M2)
# ---------------------------------------------------------------------------


async def test_saving_settings_pushes_no_price(app, api, session_factory, store):
    """The -2 % recommendation was held back by a 1 % decrease limit. Raising the limit to 10 %
    made the save apply it: pushed to the store, while the page said "Settings saved"."""
    merchant = await a_merchant(session_factory, auto_approve_max_decrease=Decimal("1.00"))
    recommendation_id = await a_recommendation(session_factory, merchant)
    api.user_id = merchant.user_id

    response = await api.client.patch("/api/v1/pricing/settings", json={"auto_approve_max_decrease": 10})

    assert response.status_code == 200, response.text
    body = response.json()
    # The answer is the settings, as before: the saved ones.
    assert set(body) == set(app.settings_routes.PricingSettingsResponse.model_fields)
    assert Decimal(str(body["auto_approve_max_decrease"])) == Decimal("10")
    assert store.pushed == []
    after = await stored_recommendation(session_factory, recommendation_id)
    assert (after.status, after.note, after.price) == (RecommendationStatus.PENDING, None, Decimal("40.00"))
    assert (await stored_settings(session_factory, merchant)).auto_approve_max_decrease == Decimal("10")


async def test_a_save_stores_when_it_was_made(api, session_factory):
    """The answer's updated_at was null however often the merchant had saved the settings (BUG-1152)."""
    merchant = await a_merchant(session_factory, auto_approve_max_decrease=Decimal("1.00"))
    assert (await stored_settings(session_factory, merchant)).updated_at is None
    api.user_id = merchant.user_id

    response = await api.client.patch("/api/v1/pricing/settings", json={"auto_approve_max_decrease": 10})

    assert response.status_code == 200, response.text
    assert response.json()["updated_at"] is not None
    assert (await stored_settings(session_factory, merchant)).updated_at is not None


# ---------------------------------------------------------------------------
# A first save stores what it is sent (nulls included)
# ---------------------------------------------------------------------------


async def test_a_first_save_stores_the_blackout_window_the_merchant_cleared(app, api, session_factory):
    merchant = await a_merchant(session_factory)  # no settings row yet
    api.user_id = merchant.user_id

    response = await api.client.patch(
        "/api/v1/pricing/settings", json={"blackout_hours_start": None, "blackout_hours_end": None}
    )

    assert response.status_code == 200, response.text
    assert (response.json()["blackout_hours_start"], response.json()["blackout_hours_end"]) == (None, None)
    saved = await stored_settings(session_factory, merchant)
    assert (saved.blackout_hours_start, saved.blackout_hours_end) == (None, None)
    # The column defaults were 0-6 UTC: 03:00 was inside them.
    assert in_blackout_at(app, saved, 3) is False


async def test_a_first_save_stores_every_null_it_is_sent(api, session_factory):
    merchant = await a_merchant(session_factory)
    api.user_id = merchant.user_id

    response = await api.client.patch("/api/v1/pricing/settings", json=dict.fromkeys(NULLABLE_SETTINGS))

    assert response.status_code == 200, response.text
    saved = await stored_settings(session_factory, merchant)
    assert {name: getattr(saved, name) for name in NULLABLE_SETTINGS} == dict.fromkeys(NULLABLE_SETTINGS)


async def test_a_first_save_stores_the_values_it_is_sent_and_the_defaults(api, session_factory):
    merchant = await a_merchant(session_factory)
    api.user_id = merchant.user_id

    response = await api.client.patch(
        "/api/v1/pricing/settings",
        json={"blackout_hours_start": 22, "blackout_hours_end": 5, "max_auto_changes_per_day": 7},
    )

    assert response.status_code == 200, response.text
    saved = await stored_settings(session_factory, merchant)
    assert (saved.blackout_hours_start, saved.blackout_hours_end, saved.max_auto_changes_per_day) == (22, 5, 7)
    assert (saved.auto_approve_enabled, saved.global_cooldown_hours, saved.recommendation_valid_hours) == (
        True,
        24,
        48,
    )


async def test_a_later_save_clears_the_blackout_window(app, api, session_factory):
    merchant = await a_merchant(session_factory, blackout_hours_start=0, blackout_hours_end=6)
    api.user_id = merchant.user_id

    response = await api.client.patch(
        "/api/v1/pricing/settings", json={"blackout_hours_start": None, "blackout_hours_end": None}
    )

    assert response.status_code == 200, response.text
    saved = await stored_settings(session_factory, merchant)
    assert (saved.blackout_hours_start, saved.blackout_hours_end) == (None, None)
    assert in_blackout_at(app, saved, 3) is False


@pytest.mark.parametrize("first_save", [True, False], ids=["first save", "later save"])
async def test_a_null_for_a_setting_that_cannot_be_empty_is_refused(api, session_factory, first_save):
    """A first save stored the column's default in its place; a later one failed the commit (500)."""
    merchant = await (
        a_merchant(session_factory) if first_save else a_merchant(session_factory, global_cooldown_hours=12)
    )
    api.user_id = merchant.user_id

    response = await api.client.patch(
        "/api/v1/pricing/settings", json={"global_cooldown_hours": None, "auto_approve_max_decrease": 15}
    )

    assert response.status_code == 422, response.text
    assert response.json() == {"detail": "These settings cannot be empty: global_cooldown_hours."}
    saved = await stored_settings(session_factory, merchant)
    if first_save:
        assert saved is None
    else:
        assert (saved.global_cooldown_hours, saved.auto_approve_max_decrease) == (12, Decimal("10"))


# ---------------------------------------------------------------------------
# The merchant's Approve and the daily limit of automatic changes (review F2)
# ---------------------------------------------------------------------------


async def test_the_merchants_fourth_approval_of_a_day_is_applied(api, session_factory, store):
    """With the default limit of 3, the 4th answered 429 "Try again tomorrow"."""
    merchant = await a_merchant(session_factory, max_auto_changes_per_day=3)
    ids = [await a_recommendation(session_factory, merchant) for _ in range(4)]
    api.user_id = merchant.user_id

    for recommendation_id in ids:
        response = await api.client.post(f"/api/v1/pricing/recommendations/{recommendation_id}/approve")
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "applied"

    assert len(store.pushed) == 4


# ---------------------------------------------------------------------------
# One text per error code, for the routes and the failure notes
# ---------------------------------------------------------------------------


def test_the_routes_answer_each_code_with_the_text_the_failure_notes_use(app):
    messages = importlib.import_module("services.pricing.approval_messages")
    codes = [*sorted(messages.APPROVAL_ERROR_MESSAGES), "SOMETHING_NEW"]
    raw = "The service's own message: Platform push failed: shopify: HTTP 500 (request id 7f3a)"

    for code in codes:
        answer = app.helpers.approval_error_to_http(app.ApprovalError(raw, code))
        assert answer.detail == {"message": messages.approval_error_message(code, raw), "error_code": code}, code

    assert messages.approval_error_message("OUT_OF_BOUNDS", raw) == raw
    assert messages.approval_error_message("SOMETHING_NEW", raw) == (
        "This recommendation could not be processed. Please try again."
    )
    assert messages.approval_error_message("ALL_PLATFORMS_FAILED", raw) == (
        "Failed to update price in your store. Please try again."
    )
