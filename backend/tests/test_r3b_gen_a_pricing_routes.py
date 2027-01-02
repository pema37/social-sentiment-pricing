"""
The generation, diagnosis and simulation routes with each kind of pricing rule, and with a linked
competitor (round 3b, step gen-a; 2026-12-23).

  BUG-921  GET ./recommendations/diagnose/{product_id} read CompetitorProduct.last_checked_at, which
           the model does not have: 500 for every product with an active competitor. It reads
           last_price_update, the time the scraper stored the price (None until it did).
  BUG-922  POST ./recommendations/generate-all and the diagnosis chose by PricingRule.product_id
           only, and missed the rules for all products, a list of products and categories. Both
           choose as the hourly task does (PricingRule.applies_to_product); a product with a priced
           competitor stays eligible without a rule.
  BUG-971  (review F6) generate-all did not say which recommendations were applied at once: each
           result carries its recommendation's status now, and the answer counts the applied ones.
  BUG-924  POST ./rules/{rule_id}/test and POST ./simulate called RuleEvaluator._evaluate_rule, which
           is async, without await, so every rule seemed to match, and then two methods that do not
           exist: 500 for every rule. They show what a generation would recommend with the rule
           now, and store nothing.

The real routes and services on a real AsyncSession (in-memory SQLite through aiosqlite), on the
real core.config, as in tests/test_r3b_guards_generate_routes.py (run with test values in the
environment and without backend/.env, as CI does). No price is read from a store, and the push to a
store is a stand-in. Nothing leaves the process.
"""

import contextlib
import importlib
import importlib.machinery
import importlib.util
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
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
from sqlalchemy import DateTime, event, inspect
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

from models.competitor import Competitor
from models.competitor_product import CompetitorProduct
from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import PriceHistory
from models.price_recommendation import PriceRecommendation
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.sentiment import Sentiment
from models.social_mention import SocialMention
from models.user import User

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

# The first test pays for importing the models, the database layer and the services.
pytestmark = pytest.mark.timeout(300)

PRICING_ROUTES = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "pricing"
# Loaded as this package, without api/v1/routes/__init__.py (which imports every router).
ROUTES_PACKAGE = "r3b_gen_a_pricing_routes_tests_pricing_routes"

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


# Everything first-party except models.*: a SQLModel table can be defined only once per process.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module")
def app():
    """The generation and simulation routes and the services on freshly imported application
    modules; the copies that were loaded before are put back afterwards."""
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
        yield SimpleNamespace(
            rate_limit=rate_limit,
            deps=importlib.import_module("core.deps"),
            session=importlib.import_module("db.session"),
            websocket=importlib.import_module("core.websocket"),
            generation_routes=importlib.import_module(f"{ROUTES_PACKAGE}._generation_endpoints"),
            simulation_routes=importlib.import_module(f"{ROUTES_PACKAGE}.simulation"),
            RecommendationService=importlib.import_module(
                "services.pricing.recommendation_service"
            ).RecommendationService,
            price_sync=importlib.import_module("services.pricing.price_sync_service"),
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
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture(autouse=True)
def no_store_reads(app):
    """Generation starts by reading the product's price from its store: no store is read here."""
    with patch.object(app.price_sync.PriceSyncService, "get_live_price", AsyncMock(return_value=None)):
        yield


@pytest.fixture(autouse=True)
def store(app):
    """Shopify takes every price (_push_to_platform is a stand-in); .pushed lists the products."""
    record = SimpleNamespace(pushed=[])

    async def push_to_platform(self, product, link, **kwargs):
        record.pushed.append(product.id)
        return {"platform": "shopify", "success": True, "new_price": float(product.current_price)}

    async def publish(envelope):
        """The realtime events go nowhere."""

    with (
        patch.object(app.ecommerce_push.EcommercePushService, "_push_to_platform", push_to_platform),
        patch.object(app.ecommerce_push, "decrypt_token", return_value="shpua_fake_token"),
        patch.object(app.websocket, "_publish_best_effort", publish),
    ):
        yield record


@pytest_asyncio.fixture
async def api(app, session_factory):
    """The generation and simulation routes on the test database; set .user_id to sign in."""
    signed_in = SimpleNamespace(user_id=None, client=None)

    async def request_session():
        async with session_factory() as session:
            yield session

    async def current_user(db: AsyncSession = Depends(app.session.get_session)):
        return await db.get(User, signed_in.user_id)

    application = FastAPI()
    application.state.limiter = app.rate_limit.limiter
    application.add_exception_handler(RateLimitExceeded, app.rate_limit.rate_limit_exceeded_handler)
    for routes in (app.generation_routes, app.simulation_routes):
        application.include_router(routes.router, prefix="/api/v1/pricing")
    application.dependency_overrides[app.session.get_session] = request_session
    application.dependency_overrides[app.deps.get_current_user] = current_user
    app.rate_limit.limiter.reset()
    transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.actualprice.test") as client:
        signed_in.client = client
        yield signed_in
    app.rate_limit.limiter.reset()


async def ask(api, method: str, path: str, **request):
    """The merchant's request to a pricing route: its answer (200), as JSON."""
    response = await api.client.request(method, f"/api/v1/pricing{path}", **request)
    assert response.status_code == 200, response.text
    return response.json()


async def generate_all(api) -> dict:
    return await ask(api, "POST", "/recommendations/generate-all")


async def diagnose(api, product_id: UUID) -> dict:
    return await ask(api, "GET", f"/recommendations/diagnose/{product_id}")


async def run_rule_test(api, rule_id: UUID, **signals) -> dict:
    """POST ./rules/{rule_id}/test, with `signals` as mock signals, or on the product's own."""
    return await ask(api, "POST", f"/rules/{rule_id}/test", json={"mock_signals": signals} if signals else None)


async def simulate(api, product_id: UUID, **signals) -> dict:
    """POST ./simulate for the product, with `signals` as mock signals, or on its own."""
    return await ask(
        api, "POST", "/simulate", json={"product_id": str(product_id), **({"mock_signals": signals} if signals else {})}
    )


# ---------------------------------------------------------------------------
# The data
# ---------------------------------------------------------------------------

# Settings under which a recommendation is applied at once for a product that is opted in to
# Auto-Pricing: no daily limit, no blackout hours (0-0 is an empty window), any confidence.
AUTOMATIC = {
    "auto_approve_enabled": True,
    "auto_approve_min_confidence": Decimal("0.00"),
    "auto_approve_max_increase": Decimal("5.00"),
    "auto_approve_max_decrease": Decimal("10.00"),
    "max_auto_changes_per_day": 0,
    "blackout_hours_start": 0,
    "blackout_hours_end": 0,
}


async def save(session_factory, *rows) -> None:
    async with session_factory() as db:
        for row in rows:
            db.add(row)
            await db.flush()
        await db.commit()


async def stored(session_factory, model) -> list:
    async with session_factory() as db:
        return list((await db.execute(select(model))).scalars().all())


async def a_merchant(session_factory, **settings) -> UUID:
    """A merchant; auto-approval is off unless `settings` say otherwise."""
    user = User(
        id=uuid4(),
        email=f"owner-{uuid4().hex[:8]}@example.com",
        username=f"owner-{uuid4().hex[:8]}",
        hashed_password="x",
        is_active=True,
    )
    await save(session_factory, user, PricingSettings(user_id=user.id, **{"auto_approve_enabled": False, **settings}))
    return user.id


async def a_product(session_factory, user_id: UUID, name: str = "Serum", **fields) -> UUID:
    """A product at 40.00."""
    now = datetime.now(UTC)
    product = Product(
        **{
            "id": uuid4(),
            "user_id": user_id,
            "name": name,
            "sku": f"SKU-{uuid4().hex[:8]}",
            "current_price": Decimal("40.00"),
            "created_at": now,
            "updated_at": now,
            **fields,
        }
    )
    await save(session_factory, product)
    return product.id


async def a_rule(session_factory, user_id: UUID, name: str = "Raise it", **fields) -> UUID:
    """A rule that matches whatever the market does (a time rule without days or hours) and raises
    the price by 5 %."""
    now = datetime.now(UTC)
    rule = PricingRule(
        **{
            "id": uuid4(),
            "user_id": user_id,
            "name": name,
            "rule_type": RuleType.TIME_BASED,
            "action": RuleAction.INCREASE_PERCENT,
            "action_value": Decimal("5.00"),
            "created_at": now,
            "updated_at": now,
            **fields,
        }
    )
    await save(session_factory, rule)
    return rule.id


def a_listing(product_id: UUID, competitor_id: UUID, name: str = "Rival", **fields) -> CompetitorProduct:
    """A page on which the competitor sells the product, at 38.00."""
    return CompetitorProduct(
        **{
            "product_id": product_id,
            "competitor_id": competitor_id,
            "competitor_product_name": f"{name} serum",
            "competitor_product_url": "https://rival.example/serum",
            "current_price": Decimal("38.00"),
            **fields,
        }
    )


async def a_competitor(
    session_factory, user_id: UUID, product_id: UUID, name: str = "Rival", competitor_id: UUID | None = None, **fields
) -> UUID:
    """A competitor that sells the product too, at 38.00."""
    competitor = Competitor(id=competitor_id or uuid4(), user_id=user_id, name=name)
    await save(session_factory, competitor, a_listing(product_id, competitor.id, name, **fields))
    return competitor.id


async def a_store_link(session_factory, user_id: UUID, product_id: UUID, **fields) -> None:
    """The product is linked to the merchant's Shopify store."""
    integration = Integration(
        id=uuid4(),
        user_id=user_id,
        platform=EcommercePlatform.SHOPIFY,
        store_url="test-store.myshopify.com",
        status=IntegrationStatus.ACTIVE,
        access_token_encrypted=b"fake-encrypted-token",
        **fields,
    )
    link = ProductIntegrationLink(
        product_id=product_id,
        integration_id=integration.id,
        external_product_id="gid://shopify/Product/1",
        external_variant_id="gid://shopify/ProductVariant/1",
        sync_enabled=True,
    )
    await save(session_factory, integration, link)


@dataclass(frozen=True)
class Shop:
    """A merchant with three products on sale, and one of the category Skin that no longer is."""

    user_id: UUID
    on_sale: dict[str, UUID]
    retired: UUID


async def a_shop(session_factory) -> Shop:
    user_id = await a_merchant(session_factory)
    on_sale = {
        name: await a_product(session_factory, user_id, name, category=category)
        for name, category in (("Serum", "Skin"), ("Cream", "Skin"), ("Lamp", "Home"))
    }
    retired = await a_product(session_factory, user_id, "Old serum", category="Skin", is_active=False)
    return Shop(user_id=user_id, on_sale=on_sale, retired=retired)


@contextlib.contextmanager
def statements(session_factory) -> Iterator[list[str]]:
    """The SQL statements sent to the database meanwhile."""
    engine = session_factory.kw["bind"].sync_engine
    sent: list[str] = []

    def record(connection, cursor, statement, parameters, context, executemany):
        sent.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        yield sent
    finally:
        event.remove(engine, "before_cursor_execute", record)


# ---------------------------------------------------------------------------
# Which products and rules generate-all and the diagnosis choose (BUG-922)
# ---------------------------------------------------------------------------

# What a rule is for (its fields, given the shop) -> the products on sale it applies to.
SCOPES: dict[str, tuple[Callable[[Shop], dict], set[str]]] = {
    "one product": (lambda shop: {"product_id": shop.on_sale["Serum"]}, {"Serum"}),
    "all products": (lambda shop: {"applies_to_all_products": True}, {"Serum", "Cream", "Lamp"}),
    "a list of products": (
        lambda shop: {
            "applies_to_products": [str(i) for i in (shop.on_sale["Serum"], shop.on_sale["Lamp"], shop.retired)]
        },
        {"Serum", "Lamp"},
    ),
    "categories": (lambda shop: {"applies_to_categories": ["Skin", "Hair"]}, {"Serum", "Cream"}),
}


@pytest.mark.parametrize("scope", SCOPES)
async def test_generate_all_finds_the_products_of_a_rule_whatever_it_is_for(api, session_factory, scope):
    shop = await a_shop(session_factory)
    fields, chosen = SCOPES[scope]
    await a_rule(session_factory, shop.user_id, **fields(shop))
    api.user_id = shop.user_id

    body = await generate_all(api)

    assert {result["product_name"] for result in body["results"]} == chosen, body["message"]
    assert (body["products_checked"], body["recommendations_created"]) == (len(chosen), len(chosen))
    assert {(rec.product_id, rec.recommended_price) for rec in await stored(session_factory, PriceRecommendation)} == {
        (shop.on_sale[name], Decimal("42.00")) for name in chosen
    }


@pytest.mark.parametrize("scope", SCOPES)
async def test_the_diagnosis_finds_the_rule_whatever_it_is_for(api, session_factory, scope):
    shop = await a_shop(session_factory)
    fields, chosen = SCOPES[scope]
    await a_rule(session_factory, shop.user_id, **fields(shop))
    api.user_id = shop.user_id

    for name, product_id in shop.on_sale.items():
        body = await diagnose(api, product_id)

        no_rules = any(issue.startswith("NO_RULES") for issue in body["issues"])
        listed = [rule["name"] for rule in body["rules"]]
        if name in chosen:
            assert (listed, no_rules, body["summary"]["has_active_rules"]) == (["Raise it"], False, True), name
            assert [rec["recommended_price"] for rec in body["recommendations"]] == ["42.00"], name
        else:
            assert (listed, no_rules, body["summary"]["has_active_rules"]) == ([], True, False), name
            assert body["recommendations"] == [], name


async def test_an_inactive_rule_chooses_no_product(api, session_factory):
    shop = await a_shop(session_factory)
    await a_rule(session_factory, shop.user_id, applies_to_all_products=True, is_active=False)
    api.user_id = shop.user_id

    body = await generate_all(api)
    diagnosis = await diagnose(api, shop.on_sale["Serum"])

    assert (body["products_checked"], body["results"]) == (0, [])
    assert [(rule["name"], rule["is_active"]) for rule in diagnosis["rules"]] == [("Raise it", False)]
    assert [issue.split(":", 1)[0] for issue in diagnosis["issues"] if "RULES" in issue] == ["NO_ACTIVE_RULES"]
    assert await stored(session_factory, PriceRecommendation) == []


async def test_a_rule_chooses_products_of_its_own_merchant_only(api, session_factory):
    """Another merchant has a rule for all products, and one that names this merchant's product:
    neither chooses it, and their own products are not touched by this merchant's request."""
    shop = await a_shop(session_factory)
    neighbour = await a_shop(session_factory)
    await a_rule(session_factory, neighbour.user_id, applies_to_all_products=True)
    await a_rule(session_factory, neighbour.user_id, product_id=shop.on_sale["Serum"])
    api.user_id = shop.user_id

    without_rules = await generate_all(api)
    diagnosis = await diagnose(api, shop.on_sale["Serum"])
    await a_rule(session_factory, shop.user_id, applies_to_all_products=True)
    with_a_rule = await generate_all(api)

    assert (without_rules["products_checked"], diagnosis["rules"]) == (0, [])
    assert any(issue.startswith("NO_RULES") for issue in diagnosis["issues"])
    assert with_a_rule["products_checked"] == 3
    recommended = await stored(session_factory, PriceRecommendation)
    assert {rec.product_id for rec in recommended} == set(shop.on_sale.values())


@pytest.mark.parametrize(
    ("listing", "eligible"),
    [
        pytest.param({"current_price": Decimal("30.00")}, True, id="priced"),
        pytest.param({"current_price": None}, False, id="without a price"),
        pytest.param({"current_price": Decimal("30.00"), "is_active": False}, False, id="no longer tracked"),
    ],
)
async def test_a_product_with_a_priced_competitor_stays_eligible_without_a_rule(
    api, session_factory, listing, eligible
):
    user_id = await a_merchant(session_factory)
    linked = await a_product(session_factory, user_id, "Linked")
    await a_product(session_factory, user_id, "Alone")
    await a_competitor(session_factory, user_id, linked, **listing)
    api.user_id = user_id

    body = await generate_all(api)

    # 40.00 is a third above the competitor: 98 % of its price is recommended.
    assert [(result["product_name"], result["recommended_price"]) for result in body["results"]] == (
        [("Linked", "29.40")] if eligible else []
    )
    assert body["recommendations_by_source"] == {"rule_based": 0, "competitor_only": int(eligible)}


async def test_choosing_takes_the_same_queries_however_many_products_and_rules(app, api, session_factory):
    shop = await a_shop(session_factory)
    await a_rule(session_factory, shop.user_id, product_id=shop.on_sale["Serum"])
    api.user_id = shop.user_id
    nothing_to_recommend = AsyncMock(return_value=None)

    with patch.object(app.RecommendationService, "generate_recommendation", nothing_to_recommend):
        with statements(session_factory) as for_one:
            one = await generate_all(api)
        for number in range(8):
            product_id = await a_product(session_factory, shop.user_id, f"Product {number}", category="New")
            await a_rule(session_factory, shop.user_id, applies_to_products=[str(product_id)])
        await a_rule(session_factory, shop.user_id, applies_to_categories=["Skin"])
        with statements(session_factory) as for_many:
            many = await generate_all(api)

    assert (one["products_checked"], many["products_checked"]) == (1, 10)
    assert len(for_many) == len(for_one)


async def test_a_rule_changed_meanwhile_counts_for_the_products_that_follow(app, api, session_factory):
    """Generating for a whole catalogue takes minutes: a maximum price that the merchant gives the
    rule meanwhile holds for the products still to come."""
    shop = await a_shop(session_factory)
    rule_id = await a_rule(session_factory, shop.user_id, applies_to_all_products=True)
    api.user_id = shop.user_id
    generate = app.RecommendationService.generate_recommendation

    async def generate_recommendation(self, *args, **kwargs):
        recommendation = await generate(self, *args, **kwargs)
        async with session_factory() as merchants_session:
            rule = await merchants_session.get(PricingRule, rule_id)
            rule.max_price = Decimal("41.00")
            await merchants_session.commit()
        return recommendation

    with patch.object(app.RecommendationService, "generate_recommendation", generate_recommendation):
        body = await generate_all(api)

    assert [result["recommended_price"] for result in body["results"]] == ["42.00", "41.00", "41.00"]


# ---------------------------------------------------------------------------
# The diagnosis of a product with a competitor (BUG-921)
# ---------------------------------------------------------------------------


NO_COMPETITOR = "NO_COMPETITOR_PRODUCTS: No competitor products linked to this product"
NO_SIGNALS = (
    "NO_COMPETITOR_SIGNALS: No competitor prices found in signals. "
    "Check that CompetitorProduct records have current_price set."
)


@pytest.mark.parametrize("available", [True, False], ids=["on sale", "sold out"])
@pytest.mark.parametrize(
    "stored_at", [None, datetime(2026, 12, 20, 8, 30, tzinfo=UTC)], ids=["price not dated", "price dated"]
)
async def test_the_diagnosis_of_a_product_with_a_competitor_says_when_its_price_was_stored(
    api, session_factory, stored_at, available
):
    user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, user_id)
    rival = await a_competitor(
        session_factory, user_id, product_id, last_price_update=stored_at, price_available=available
    )
    api.user_id = user_id

    body = await diagnose(api, product_id)

    assert body["competitors"] == [
        {
            "competitor_id": str(rival),
            "competitor_name": "Rival",
            "competitor_product_name": "Rival serum",
            "current_price": "38.00",
            "price_available": available,
            "last_price_update": stored_at and stored_at.isoformat(),
            "last_checked_at": None,
            "last_check_error": None,
        }
    ]
    assert body["summary"]["has_competitor_prices"] is True


async def test_the_diagnosis_names_a_cooldown_for_the_product_that_has_it(api, session_factory):
    """A rule for several products waits for the one it recommended a price for (2026-12-24)."""
    api.user_id = await a_merchant(session_factory)
    first, second = [await a_product(session_factory, api.user_id, name) for name in ("First", "Second")]
    await a_rule(session_factory, api.user_id, "Everything", applies_to_all_products=True)

    await ask(api, "POST", f"/recommendations/generate/{first}")
    again, other = await diagnose(api, first), await diagnose(api, second)

    (rule,) = again["rules"]
    assert rule["in_cooldown"] is True
    waits = f"RULE_COOLDOWN: Rule 'Everything' is in cooldown for this product until {rule['cooldown_until']}"
    assert waits in again["issues"]
    assert (other["issues"], len(other["recommendations"])) == ([NO_COMPETITOR, NO_SIGNALS], 1)


async def test_the_diagnosis_finds_no_fault_in_a_rule_for_any_competitor(api, session_factory):
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    await a_competitor(session_factory, api.user_id, product_id)
    await a_rule(session_factory, api.user_id, product_id=product_id, **COMPETITIVE, action=RuleAction.MATCH_COMPETITOR)

    body = await diagnose(api, product_id)

    assert (body["issues"], [found["recommended_price"] for found in body["recommendations"]]) == ([], ["38.00"])


@pytest.mark.parametrize("price", [Decimal("38.00"), None], ids=["priced", "without a price"])
async def test_the_diagnosis_finds_a_rules_competitor_by_its_name_as_the_engine_does(api, session_factory, price):
    """Entries of one name are one competitor. The rule names the entry of another product (2026-12-30)."""
    api.user_id = await a_merchant(session_factory)
    product_id, lamp = [await a_product(session_factory, api.user_id, name) for name in ("Serum", "Lamp")]
    named = await a_competitor(session_factory, api.user_id, lamp, " RIVAL")
    await a_competitor(session_factory, api.user_id, product_id, current_price=price)
    match = {**COMPETITIVE, "competitor_id": named, "action": RuleAction.MATCH_COMPETITOR}
    await a_rule(session_factory, api.user_id, product_id=product_id, **match)

    body = await diagnose(api, product_id)

    if price:
        assert (body["issues"], [found["recommended_price"] for found in body["recommendations"]]) == ([], ["38.00"])
    else:  # what is wrong is its price, not its link
        assert [issue for issue in body["issues"] if issue.startswith("COMPETITOR_NOT_LINKED")] == []
        assert "NO_COMPETITOR_PRICE: Competitor 'Rival' has no price set" in body["issues"]


@pytest.mark.parametrize("linked", [True, False], ids=["another one is linked", "none is linked"])
async def test_the_diagnosis_names_a_rules_competitor_that_is_not_linked(api, session_factory, linked):
    api.user_id = await a_merchant(session_factory)
    product_id, lamp = [await a_product(session_factory, api.user_id, name) for name in ("Serum", "Lamp")]
    named = await a_competitor(session_factory, api.user_id, lamp, "Acme")
    if linked:
        await a_competitor(session_factory, api.user_id, product_id)
    follows = {**COMPETITIVE, "competitor_id": named}
    await a_rule(session_factory, api.user_id, "Follow Acme", product_id=product_id, **follows)

    body = await diagnose(api, product_id)

    assert [issue for issue in body["issues"] if issue.startswith("COMPETITOR_NOT_LINKED")] == [
        f"COMPETITOR_NOT_LINKED: Rule 'Follow Acme' references competitor {named} but no CompetitorProduct links "
        "that competitor to this product"
    ]


async def test_the_diagnosis_shows_the_percentage_an_undercut_of_the_old_form_goes_by(api, session_factory):
    """The old form asked for an "Action Value (e.g., 29.99)": a rule saved before 2026-12-24 goes 5 % below."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    undercut = {**COMPETITIVE, "action": RuleAction.UNDERCUT_COMPETITOR, "action_value": Decimal("29.99")}
    for name, day in (("Old", 23), ("New", 24)):
        saved = datetime(2026, 12, day, 12, tzinfo=UTC)
        times = {"created_at": saved, "updated_at": saved}
        await a_rule(session_factory, api.user_id, name, product_id=product_id, **undercut, **times)

    body = await diagnose(api, product_id)

    assert {rule["name"]: rule["action_value"] for rule in body["rules"]} == {"Old": "5.00", "New": "29.99"}


async def test_the_diagnosis_names_the_price_position_that_holds_a_rule_back(api, session_factory):
    """The product costs 40.00, the competitor asks 38.00. Matching the competitor needs no position,
    and an inactive rule is not held back by its own."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    await a_competitor(session_factory, api.user_id, product_id)
    for name, fields in {
        "Cheaper": {"price_position": "below"},
        "Same": {"price_position": "match"},
        "Dearer": {"price_position": "above"},
        "Matching": {"price_position": "below", "action": RuleAction.MATCH_COMPETITOR},
        "Inactive": {"price_position": "below", "is_active": False},
    }.items():
        await a_rule(session_factory, api.user_id, name, product_id=product_id, **COMPETITIVE, **fields)

    body = await diagnose(api, product_id)

    prices = "Yours is 40.00, the competitor's 38.00"
    assert {issue for issue in body["issues"] if issue.startswith("PRICE_POSITION")} == {
        f"PRICE_POSITION: Rule 'Cheaper' acts only while your price is below the competitor's. {prices}",
        f"PRICE_POSITION: Rule 'Same' acts only while your price is about the same as the competitor's. {prices}",
    }


# ---------------------------------------------------------------------------
# What generate-all says of the recommendations applied at once (BUG-971, review F6)
# ---------------------------------------------------------------------------

ANSWER = {"message", "products_checked", "recommendations_created", "recommendations_by_source", "results"}
RECOMMENDED = {
    "product_id",
    "product_name",
    "success",
    "recommendation_id",
    "current_price",
    "recommended_price",
    "change_percent",
    "confidence_score",
    "data_source",
    "requires_approval",
}


async def test_generate_all_says_which_recommendations_were_applied_at_once(app, api, session_factory, store):
    user_id = await a_merchant(session_factory, **AUTOMATIC)
    products = {
        # Opted in to Auto-Pricing and linked to a store: applied at once.
        "Applied": await a_product(session_factory, user_id, "Applied", auto_pricing_enabled=True),
        # Not opted in: left for the merchant.
        "For review": await a_product(session_factory, user_id, "For review"),
        # Opted in, but linked to no store: its push fails, and it is left for the merchant.
        "Not pushed": await a_product(session_factory, user_id, "Not pushed", auto_pricing_enabled=True),
        # Its generation fails.
        "Failed": await a_product(session_factory, user_id, "Failed", auto_pricing_enabled=True),
        # Its rule sets the price it has: nothing to recommend.
        "Unchanged": await a_product(session_factory, user_id, "Unchanged", auto_pricing_enabled=True),
    }
    await a_store_link(session_factory, user_id, products["Applied"])
    for name, product_id in products.items():
        same_price = {"action": RuleAction.SET_ABSOLUTE, "action_value": Decimal("40.00")}
        await a_rule(session_factory, user_id, product_id=product_id, **(same_price if name == "Unchanged" else {}))
    api.user_id = user_id
    generate = app.RecommendationService.generate_recommendation

    async def generate_recommendation(self, product, *args, **kwargs):
        # The identity, not product.id: a failed push before it expired the instance.
        if inspect(product).identity == (products["Failed"],):
            raise RuntimeError("the signals are not available")
        return await generate(self, product, *args, **kwargs)

    with patch.object(app.RecommendationService, "generate_recommendation", generate_recommendation):
        body = await generate_all(api)

    assert set(body) == ANSWER | {"recommendations_applied"}
    assert (body["products_checked"], body["recommendations_created"], body["recommendations_applied"]) == (5, 3, 1)
    results = {result["product_name"]: result for result in body["results"]}
    assert {name: result.get("status") for name, result in results.items()} == {
        "Applied": "applied",
        "For review": "pending",
        "Not pushed": "pending",
        "Failed": None,
        "Unchanged": None,
    }
    for name in ("Applied", "For review", "Not pushed"):
        assert set(results[name]) == RECOMMENDED | {"status"}
    assert set(results["Failed"]) == {"product_id", "product_name", "success", "error"}
    assert set(results["Unchanged"]) == {"product_id", "product_name", "success", "recommendation_id", "message"}
    # What was applied is what the store got.
    assert store.pushed == [products["Applied"]]
    prices = {product.name: product.current_price for product in await stored(session_factory, Product)}
    assert prices == {name: Decimal("42.00") if name == "Applied" else Decimal("40.00") for name in products}


@pytest.mark.parametrize("by_rule", [True, False], ids=["by a rule", "by a competitor's price"])
async def test_the_diagnosis_changes_no_price(api, session_factory, store, by_rule):
    """It is a GET: whatever the merchant's settings, it stores no recommendation and applies none (BUG-1039)."""
    user_id = await a_merchant(session_factory, **AUTOMATIC | {"auto_approve_max_decrease": Decimal("50.00")})
    product_id = await a_product(session_factory, user_id, auto_pricing_enabled=True)
    await a_store_link(session_factory, user_id, product_id)
    if by_rule:
        await a_rule(session_factory, user_id, product_id=product_id)
    else:
        # 98 % of it is 16.7 % less: inside the 20 % that automatic changes move a price in total.
        await a_competitor(session_factory, user_id, product_id, current_price=Decimal("34.00"))
    api.user_id = user_id

    [found] = (await diagnose(api, product_id))["recommendations"]

    assert found["status"] == "preview"
    assert store.pushed == []
    assert [product.current_price for product in await stored(session_factory, Product)] == [Decimal("40.00")]
    assert await stored(session_factory, PriceRecommendation) == []
    # Generate Recommendations applies it at once.
    assert (await generate_all(api))["recommendations_applied"] == 1


async def test_generate_all_without_products_says_that_none_was_applied(api, session_factory):
    api.user_id = await a_merchant(session_factory, **AUTOMATIC)
    await a_product(session_factory, api.user_id)  # no rule, no competitor

    body = await generate_all(api)

    assert set(body) == ANSWER | {"recommendations_applied"}
    assert body["message"].startswith("No eligible products found.")
    assert (body["products_checked"], body["recommendations_created"], body["recommendations_applied"]) == (0, 0, 0)


# ---------------------------------------------------------------------------
# Testing a rule and simulating a price (BUG-924)
# ---------------------------------------------------------------------------

ABOVE_HALF = {
    "rule_type": RuleType.SENTIMENT_THRESHOLD,
    "sentiment_threshold": Decimal("0.50"),
    "sentiment_direction": "above",
}
NO_NEW_PRICE = "The rule matches, but gives no new price: nothing would be recommended"


async def test_testing_a_rule_that_matches_shows_its_price(api, session_factory):
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    rule_id = await a_rule(session_factory, api.user_id, product_id=product_id, **ABOVE_HALF)

    body = await run_rule_test(api, rule_id, sentiment_score=0.8)

    assert body["would_trigger"] is True
    assert body["match_details"] == {
        "rule_type": "sentiment_threshold",
        "sentiment_score": 0.8,
        "threshold": 0.5,
        "direction": "above",
    }
    assert (body["calculated_price"], body["change_percent"]) == ("42.00", "5.00")
    assert body["reason"] == "Rule would change price from $40.00 to $42.00 (+5.00%)"


async def test_a_rule_that_is_tried_out_names_the_currency(api, session_factory):
    """BUG-687: Canadian dollars were shown with a "$" too."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    await a_store_link(session_factory, api.user_id, product_id, settings={"store_currency": "CAD"})
    rule_id = await a_rule(session_factory, api.user_id, product_id=product_id, **ABOVE_HALF)

    tested = await run_rule_test(api, rule_id, sentiment_score=0.8)
    simulated = await simulate(api, product_id, sentiment_score=0.8)

    assert tested["reason"] == "Rule would change price from 40.00 CAD to 42.00 CAD (+5.00%)"
    assert [rule["reason"] for rule in simulated["triggered_rules"]] == ["Would change price to 42.00 CAD (+5.00%)"]


async def test_testing_a_rule_that_does_not_match_says_so(api, session_factory):
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    rule_id = await a_rule(session_factory, api.user_id, product_id=product_id, **ABOVE_HALF)

    for body in (await run_rule_test(api, rule_id, sentiment_score=0.2), await run_rule_test(api, rule_id)):
        assert (body["would_trigger"], body["match_details"]) == (False, None)
        assert (body["calculated_price"], body["change_percent"]) == (None, None)
        assert body["reason"] == "Rule conditions not met"


async def a_priced_shop(session_factory) -> tuple[UUID, dict[str, UUID]]:
    """A merchant's products, stored in another order than by name; the first by name is no longer on sale."""
    user_id = await a_merchant(session_factory)
    prices = {"Serum": ("Skin", "40.00"), "Cream": ("Skin", "20.00"), "Lamp": ("Home", "60.00")}
    products = {
        name: await a_product(session_factory, user_id, name, category=category, current_price=Decimal(price))
        for name, (category, price) in prices.items()
    }
    retired = {"category": "Skin", "is_active": False, "current_price": Decimal("10.00")}
    products["An old cream"] = await a_product(session_factory, user_id, "An old cream", **retired)
    await a_product(session_factory, await a_merchant(session_factory), "Another merchant's", category="Skin")
    return user_id, products


@pytest.mark.parametrize(
    ("scope", "tested_on", "price"),
    [
        pytest.param({"applies_to_all_products": True}, "Cream", "21.00", id="all products"),
        pytest.param({"applies_to_products": ["Serum", "Lamp", "An old cream"]}, "Lamp", "63.00", id="a list"),
        pytest.param({"applies_to_categories": ["Hair", "Skin"]}, "Cream", "21.00", id="categories"),
        pytest.param({"applies_to_products": ["An old cream"]}, "An old cream", "10.50", id="only one not on sale"),
        pytest.param({"product_id": "Serum", "applies_to_all_products": True}, "Serum", "42.00", id="its own product"),
    ],
)
async def test_a_rule_is_tested_on_its_own_product_or_the_first_it_applies_to(
    api, session_factory, scope, tested_on, price
):
    """By name, those on sale first. The test answered 404 for a rule without a product of its own (2026-12-30)."""
    api.user_id, products = await a_priced_shop(session_factory)
    fields = dict(scope)
    if "product_id" in fields:
        fields["product_id"] = products[fields["product_id"]]
    if "applies_to_products" in fields:
        fields["applies_to_products"] = [str(products[name]) for name in fields["applies_to_products"]]
    rule_id = await a_rule(session_factory, api.user_id, **fields)

    body = await run_rule_test(api, rule_id)

    assert (body["product_id"], body["product_name"]) == (str(products[tested_on]), tested_on)
    assert body["calculated_price"] == price


async def test_of_two_products_of_one_name_the_rule_is_tested_on_the_smaller_id(api, session_factory):
    api.user_id = await a_merchant(session_factory)
    for number in (2, 1, 3):
        await a_product(session_factory, api.user_id, id=UUID(int=number))
    rule_id = await a_rule(session_factory, api.user_id, applies_to_all_products=True)

    assert (await run_rule_test(api, rule_id))["product_id"] == str(UUID(int=1))


@pytest.mark.parametrize(
    "scope",
    [
        pytest.param({"applies_to_categories": ["Hair"]}, id="a category without a product"),
        pytest.param({"applies_to_products": [str(uuid4())]}, id="a product that is gone"),
        pytest.param({}, id="nothing"),
    ],
)
async def test_a_rule_that_applies_to_no_product_cannot_be_tested(api, session_factory, scope):
    api.user_id, _ = await a_priced_shop(session_factory)
    rule_id = await a_rule(session_factory, api.user_id, **scope)

    answer = await api.client.post(f"/api/v1/pricing/rules/{rule_id}/test")

    assert (answer.status_code, answer.json()) == (
        404,
        {"detail": "This rule applies to none of your products, so there is nothing to test it on"},
    )


async def test_a_simulation_shows_each_rule_and_the_one_that_decides(api, session_factory):
    """The rules for the product, by priority: one for its category counts; an inactive one, one
    for another product and another merchant's do not."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id, category="Skin")
    other = await a_product(session_factory, api.user_id, "Lamp")
    below = {**ABOVE_HALF, "sentiment_threshold": Decimal("0.10"), "sentiment_direction": "below"}
    ten = {**ABOVE_HALF, "action_value": Decimal("10.00")}
    await a_rule(session_factory, api.user_id, "By category", applies_to_categories=["Skin"], priority=1)
    await a_rule(session_factory, api.user_id, "Liked", product_id=product_id, priority=2, **ten)
    await a_rule(session_factory, api.user_id, "Disliked", applies_to_all_products=True, priority=3, **below)
    await a_rule(session_factory, api.user_id, "Inactive", product_id=product_id, is_active=False, priority=4)
    await a_rule(session_factory, api.user_id, "Another product's", product_id=other, priority=5)
    neighbour = await a_merchant(session_factory)
    await a_rule(session_factory, neighbour, "Another merchant's", applies_to_all_products=True, priority=6)

    body = await simulate(api, product_id, sentiment_score=0.8)

    shown = [
        (rule["rule_name"], rule["would_trigger"], rule["calculated_price"], rule["reason"])
        for rule in body["triggered_rules"]
    ]
    assert shown == [
        ("Disliked", False, None, "Conditions not met"),
        ("Liked", True, "44.00", "Would change price to $44.00 (+10.00%)"),
        ("By category", True, "42.00", "Would change price to $42.00 (+5.00%)"),
    ]
    assert (body["rules_evaluated"], body["rules_triggered"]) == (3, 2)
    assert {(rule["product_id"], rule["product_name"]) for rule in body["triggered_rules"]} == {
        (str(product_id), "Serum")
    }
    assert body["best_recommendation"] == {
        "rule_id": body["triggered_rules"][1]["rule_id"],
        "rule_name": "Liked",
        "recommended_price": 44.0,
        "change_percent": 10.0,
    }


COMPETITIVE = {"rule_type": RuleType.COMPETITOR_RELATIVE}

# The rule's fields (given the competitor at 38.00), the fields of the product at 40.00, and the
# price and change that a generation recommends.
PRICED: dict[str, tuple[Callable[[UUID], dict], dict, str, str]] = {
    "a percentage": (lambda rival: {}, {}, "42.00", "5.00"),
    "a fixed price": (
        lambda rival: {"action": RuleAction.SET_ABSOLUTE, "action_value": Decimal("39.99")},
        {},
        "39.99",
        "-0.03",  # -0.025, rounded as a generation rounds it
    ),
    "a competitor's price": (
        lambda rival: {**COMPETITIVE, "competitor_id": rival, "action": RuleAction.MATCH_COMPETITOR},
        {},
        "38.00",
        "-5.00",
    ),
    "a margin below a competitor": (
        lambda rival: {
            **COMPETITIVE,
            "competitor_id": rival,
            "competitor_margin_percent": Decimal("10.00"),
            "action": RuleAction.UNDERCUT_COMPETITOR,
        },
        {},
        "34.20",
        "-14.50",
    ),
    "the lowest competitor price": (
        lambda rival: {**COMPETITIVE, "action": RuleAction.MATCH_COMPETITOR},
        {},
        "38.00",
        "-5.00",
    ),
    "the form's percentage below the lowest competitor price": (
        lambda rival: {**COMPETITIVE, "action": RuleAction.UNDERCUT_COMPETITOR, "action_value": Decimal("10.00")},
        {},
        "34.20",
        "-14.50",
    ),
    "capped at the rule's maximum change": (
        lambda rival: {"action_value": Decimal("50.00"), "max_change_percent": Decimal("8.00")},
        {},
        "43.20",
        "8.00",
    ),
    "held at the product's maximum": (
        lambda rival: {"action_value": Decimal("10.00")},
        {"max_price": Decimal("41.00")},
        "41.00",
        "2.50",
    ),
    "held at the rule's maximum, not the product's": (
        lambda rival: {"action_value": Decimal("10.00"), "max_price": Decimal("43.00")},
        {"max_price": Decimal("41.00")},
        "43.00",
        "7.50",
    ),
    "held at the product's minimum": (
        lambda rival: {"action": RuleAction.DECREASE_PERCENT, "action_value": Decimal("10.00")},
        {"min_price": Decimal("38.50")},
        "38.50",
        "-3.75",
    ),
    "a minimum past the rule's maximum change": (
        lambda rival: {"max_change_percent": Decimal("8.00")},
        {"min_price": Decimal("50.00")},
        "50.00",
        "25.00",
    ),
}


@pytest.mark.parametrize("case", PRICED)
async def test_a_test_and_a_simulation_show_the_price_a_generation_recommends(api, session_factory, case):
    rule_fields, product_fields, price, change = PRICED[case]
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id, **product_fields)
    rival = await a_competitor(session_factory, api.user_id, product_id)
    rule_id = await a_rule(session_factory, api.user_id, product_id=product_id, **rule_fields(rival))

    tested = await run_rule_test(api, rule_id)
    simulated = await simulate(api, product_id)
    generated = await ask(api, "POST", f"/recommendations/generate/{product_id}")

    assert (generated["recommended_price"], generated["change_percent"]) == (price, change)
    assert (tested["would_trigger"], tested["calculated_price"], tested["change_percent"]) == (True, price, change)
    (rule,) = simulated["triggered_rules"]
    assert (rule["would_trigger"], rule["calculated_price"], rule["change_percent"]) == (True, price, change)
    best = simulated["best_recommendation"]
    assert (best["rule_id"], best["recommended_price"], best["change_percent"]) == (
        str(rule_id),
        float(price),
        float(change),
    )


async def test_a_competitor_matched_by_its_name_gives_the_price(api, session_factory):
    """The rule names another entry of the same shop, which does not sell this product. A cheaper
    competitor does not count."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    lamp = await a_product(session_factory, api.user_id, "Lamp")
    named = await a_competitor(session_factory, api.user_id, lamp, "Rival", current_price=Decimal("90.00"))
    await a_competitor(session_factory, api.user_id, product_id, " RIVAL")
    await a_competitor(session_factory, api.user_id, product_id, "Cheaper", current_price=Decimal("36.00"))
    match = {**COMPETITIVE, "competitor_id": named, "action": RuleAction.MATCH_COMPETITOR}
    rule_id = await a_rule(session_factory, api.user_id, product_id=product_id, **match)

    tested = await run_rule_test(api, rule_id)
    simulated = await simulate(api, product_id)
    generated = await ask(api, "POST", f"/recommendations/generate/{product_id}")

    assert tested["calculated_price"] == "38.00"
    assert simulated["triggered_rules"][0]["calculated_price"] == "38.00"
    assert generated is not None
    assert generated["recommended_price"] == "38.00"


# ---------------------------------------------------------------------------
# Which competitor price counts: the lowest, in whatever order the database gives them (2026-12-24)
# ---------------------------------------------------------------------------


async def generated_details(api, session_factory, product_id: UUID) -> tuple[Decimal, dict]:
    """The price a generation recommends for the product, and what it says of the match."""
    await ask(api, "POST", f"/recommendations/generate/{product_id}")
    (recommendation,) = await stored(session_factory, PriceRecommendation)
    return recommendation.recommended_price, recommendation.factors["match_details"]


@pytest.mark.parametrize("prices", [("35.00", "39.00"), ("39.00", "35.00")], ids=["stored first", "stored last"])
async def test_of_a_competitors_listings_the_lowest_price_counts(api, session_factory, prices):
    """A shop can sell a product on several pages. A page no longer tracked, or without a price, does
    not count."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    first, second = ({"id": UUID(int=n), "current_price": Decimal(price)} for n, price in enumerate(prices))
    rival = await a_competitor(session_factory, api.user_id, product_id, **first)
    not_counted = (
        {"current_price": Decimal("20.00"), "is_active": False},
        {"current_price": None},
        {"current_price": 0},
    )
    for listing in (second, *not_counted):
        await save(session_factory, a_listing(product_id, rival, **listing))
    match = {**COMPETITIVE, "competitor_id": rival, "action": RuleAction.MATCH_COMPETITOR}
    rule_id = await a_rule(session_factory, api.user_id, product_id=product_id, **match)

    tested = await run_rule_test(api, rule_id)
    simulated = await simulate(api, product_id)
    price, details = await generated_details(api, session_factory, product_id)

    assert (tested["calculated_price"], simulated["best_recommendation"]["recommended_price"]) == ("35.00", 35.0)
    assert (price, details["competitor_price"]) == (Decimal("35.00"), 35.0)


@pytest.mark.parametrize("cheaper", [1, 2], ids=["the smaller id", "the larger id"])
async def test_of_two_entries_with_the_competitors_name_the_lowest_price_counts(api, session_factory, cheaper):
    """The rule names an entry of the shop that does not sell the product; two others do."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    lamp = await a_product(session_factory, api.user_id, "Lamp")
    named = await a_competitor(session_factory, api.user_id, lamp)
    for number in (1, 2):
        price = Decimal("35.00" if number == cheaper else "39.00")
        entry = UUID(int=number)
        await a_competitor(session_factory, api.user_id, product_id, "rival ", entry, current_price=price)
    match = {**COMPETITIVE, "competitor_id": named, "action": RuleAction.MATCH_COMPETITOR}
    await a_rule(session_factory, api.user_id, product_id=product_id, **match)

    price, details = await generated_details(api, session_factory, product_id)

    assert (price, details["competitor_id"]) == (Decimal("35.00"), str(UUID(int=cheaper)))


# What the page said when it was last read: the product cannot be bought there.
SOLD_OUT = {"current_price": Decimal("34.00"), "price_available": False}


@pytest.mark.parametrize("decides", ["a rule for the competitor", "a rule for any competitor", "no rule"])
@pytest.mark.parametrize("sold_out", [1, 2], ids=["stored first", "stored last"])
async def test_a_sold_out_page_does_not_count_beside_one_on_sale(api, session_factory, sold_out, decides):
    """Of the same competitor, at 35.00. The lower price of the page that is sold out decided (2026-12-29)."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    on_sale = {"current_price": Decimal("35.00")}
    pages = [{"id": UUID(int=number), **(SOLD_OUT if number == sold_out else on_sale)} for number in (1, 2)]
    rival = await a_competitor(session_factory, api.user_id, product_id, **pages[0])
    await save(session_factory, a_listing(product_id, rival, **pages[1]))
    if decides != "no rule":
        competitor = {"competitor_id": rival if decides == "a rule for the competitor" else None}
        match = {**COMPETITIVE, **competitor, "action": RuleAction.MATCH_COMPETITOR}
        await a_rule(session_factory, api.user_id, product_id=product_id, **match)

    price, details = await generated_details(api, session_factory, product_id)

    assert (price, details["competitor_price"]) == (Decimal("34.30" if decides == "no rule" else "35.00"), 35.0)


@pytest.mark.parametrize("named", ["the one sold out", "the one on sale", "a third one", "none"])
async def test_a_sold_out_page_does_not_count_beside_one_of_an_entry_with_the_same_name(api, session_factory, named):
    """For a rule, entries of one name are one competitor (RuleEvaluator._match_competitor_by_name)."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    lamp = await a_product(session_factory, api.user_id, "Lamp")
    entries = {
        "the one sold out": await a_competitor(session_factory, api.user_id, product_id, " RIVAL", **SOLD_OUT),
        "the one on sale": await a_competitor(session_factory, api.user_id, product_id),
        "a third one": await a_competitor(session_factory, api.user_id, lamp),
        "none": None,
    }
    match = {**COMPETITIVE, "competitor_id": entries[named], "action": RuleAction.MATCH_COMPETITOR}
    await a_rule(session_factory, api.user_id, product_id=product_id, **match)

    price, details = await generated_details(api, session_factory, product_id)

    assert (price, details["competitor_id"]) == (Decimal("38.00"), str(entries["the one on sale"]))


@pytest.mark.parametrize(
    "beside",
    [
        pytest.param([], id="nothing"),
        pytest.param([{**SOLD_OUT, "current_price": Decimal("36.00")}], id="a dearer page, sold out too"),
        pytest.param([{"current_price": None}, {"current_price": 0}], id="a page without a price"),
        pytest.param([{"current_price": Decimal("20.00"), "is_active": False}], id="a page no longer tracked"),
        pytest.param([{"current_price": Decimal("20.00"), "currency": "EUR"}], id="a page in another currency"),
    ],
)
async def test_a_sold_out_page_counts_when_no_other_one_gives_a_price(api, session_factory, beside):
    """The competitor's last price, rather than none."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    await a_store_link(session_factory, api.user_id, product_id, settings={"store_currency": "USD"})
    rival = await a_competitor(session_factory, api.user_id, product_id, **SOLD_OUT)
    for page in beside:
        await save(session_factory, a_listing(product_id, rival, **page))
    match = {**COMPETITIVE, "competitor_id": rival, "action": RuleAction.MATCH_COMPETITOR}
    await a_rule(session_factory, api.user_id, product_id=product_id, **match)

    price, details = await generated_details(api, session_factory, product_id)

    assert (price, details["competitor_price"]) == (Decimal("34.00"), 34.0)


@pytest.mark.parametrize("prices", [("35.00", "60.00"), ("60.00", "35.00")], ids=["stored first", "stored last"])
async def test_without_a_rule_the_lowest_competitor_price_counts(api, session_factory, prices):
    """The product costs 40.00: by the dearer competitor alone its price would go up."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    rivals = {
        price: await a_competitor(session_factory, api.user_id, product_id, current_price=Decimal(price))
        for price in prices
    }

    price, details = await generated_details(api, session_factory, product_id)

    assert price == Decimal("34.30")  # 98 % of the lowest
    assert (details["competitor_id"], details["competitor_price"]) == (str(rivals["35.00"]), 35.0)


@pytest.mark.parametrize("by_rule", [True, False], ids=["by a rule", "without a rule"])
@pytest.mark.parametrize("numbers", [(1, 2), (2, 1)], ids=["stored first", "stored last"])
async def test_of_two_competitors_at_the_lowest_price_the_same_one_is_named(api, session_factory, numbers, by_rule):
    """The one whose listing has the smaller id, not the one the database happens to give first."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    lowest = {"current_price": Decimal("35.00")}
    rivals = {
        number: await a_competitor(session_factory, api.user_id, product_id, id=UUID(int=number), **lowest)
        for number in numbers
    }
    if by_rule:
        match = {**COMPETITIVE, "action": RuleAction.MATCH_COMPETITOR}
        await a_rule(session_factory, api.user_id, product_id=product_id, **match)

    _, details = await generated_details(api, session_factory, product_id)

    assert details["competitor_id"] == str(rivals[1])


@pytest.mark.parametrize("matched", ["by its id", "by its name", "as the cheapest"])
async def test_the_details_of_an_undercut_name_the_percentage_it_goes_by(api, session_factory, matched):
    """The form keeps it in action_value. The page of the recommendation said "Rule margin 0.0%"."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    lamp = await a_product(session_factory, api.user_id, "Lamp")
    rivals = {
        "by its id": await a_competitor(session_factory, api.user_id, product_id),
        "by its name": await a_competitor(session_factory, api.user_id, lamp),  # another entry of the same shop
        "as the cheapest": None,
    }
    undercut = {**COMPETITIVE, "action": RuleAction.UNDERCUT_COMPETITOR, "action_value": Decimal("10.00")}
    await a_rule(session_factory, api.user_id, product_id=product_id, competitor_id=rivals[matched], **undercut)

    price, details = await generated_details(api, session_factory, product_id)

    assert (price, details["margin_percent"]) == (Decimal("34.20"), 10.0)
    assert ("matched_by" in details) == (matched == "by its name")


# ---------------------------------------------------------------------------
# A rule that matches and gives no new price: the product's own, or none at all (2026-12-24)
# ---------------------------------------------------------------------------

PASSED_OVER = (
    "The rule matches, but its action gives no price: it is passed over; "
    "without another rule the lowest competitor price decides"
)

# Rules that match the product at 40.00 and give no price at all. The form took the first four until 2026-12-24.
WITHOUT_PRICE = {
    "set to 0": {"action": RuleAction.SET_ABSOLUTE, "action_value": Decimal("0.00")},
    "100 % less": {"action": RuleAction.DECREASE_PERCENT, "action_value": Decimal("100.00")},
    "100 % below the competitor": {
        **COMPETITIVE,
        "action": RuleAction.UNDERCUT_COMPETITOR,
        "action_value": Decimal("100.00"),
    },
    "a margin of 120 % below the competitor": {
        **COMPETITIVE,
        "action": RuleAction.UNDERCUT_COMPETITOR,
        "competitor_margin_percent": Decimal("120.00"),
    },
    "the price of a competitor that does not sell it": {
        "action": RuleAction.MATCH_COMPETITOR,
        "competitor_id": uuid4(),
    },
    "less than half a cent": {
        "action": RuleAction.DECREASE_PERCENT,
        "action_value": Decimal("99.99"),
        "max_change_percent": Decimal("100.00"),
    },
    # The API took any number until 2026-12-24.
    "more than can be counted in cents": {
        "action": RuleAction.SET_ABSOLUTE,
        "action_value": Decimal("1e30"),
        "max_change_percent": Decimal("1e31"),
    },
}


def without_price(names) -> set[str]:
    """What the diagnosis says of these rules."""
    return {
        f"RULE_GIVES_NO_PRICE: Rule '{name}' matches, but its action gives no price, so it is passed over"
        for name in names
    }


def rules_without_price(diagnosis: dict) -> set[str]:
    return {issue for issue in diagnosis["issues"] if issue.startswith("RULE_GIVES_NO_PRICE")}


@pytest.mark.parametrize("kind", WITHOUT_PRICE)
async def test_a_rule_without_a_price_does_not_hold_back_the_next_one(api, session_factory, kind):
    """The rule that gave the price is the one recorded, and the one that waits for its cooldown."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    await a_competitor(session_factory, api.user_id, product_id)  # too close to 40.00 to change it by itself
    scope = {"product_id": product_id}
    first = await a_rule(session_factory, api.user_id, "First", **scope, priority=2, **WITHOUT_PRICE[kind])
    second = await a_rule(session_factory, api.user_id, "Second", **scope, priority=1)

    tested = await run_rule_test(api, first)
    simulated = await simulate(api, product_id)
    generated = await ask(api, "POST", f"/recommendations/generate/{product_id}")

    # The test answers for its one rule.
    assert (tested["would_trigger"], tested["calculated_price"], tested["reason"]) == (True, None, NO_NEW_PRICE)
    assert [(rule["rule_name"], rule["calculated_price"], rule["reason"]) for rule in simulated["triggered_rules"]] == [
        ("First", None, PASSED_OVER),
        ("Second", "42.00", "Would change price to $42.00 (+5.00%)"),
    ]
    assert simulated["best_recommendation"]["rule_id"] == str(second)
    assert generated["recommended_price"] == "42.00"
    (recommendation,) = await stored(session_factory, PriceRecommendation)
    assert recommendation.triggered_rule_id == second
    assert [rule.id for rule in await stored(session_factory, PricingRule) if rule.last_triggered_at] == [second]


@pytest.mark.parametrize("kind", WITHOUT_PRICE)
async def test_a_rule_without_a_price_does_not_hold_back_a_competitors_price(api, session_factory, kind):
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    await a_competitor(session_factory, api.user_id, product_id, current_price=Decimal("30.00"))
    await a_rule(session_factory, api.user_id, product_id=product_id, **WITHOUT_PRICE[kind])

    simulated = await simulate(api, product_id)
    generated = await ask(api, "POST", f"/recommendations/generate/{product_id}")

    assert simulated["best_recommendation"] is None
    assert generated["recommended_price"] == "29.40"
    (recommendation,) = await stored(session_factory, PriceRecommendation)
    (rule,) = await stored(session_factory, PricingRule)
    assert (recommendation.triggered_rule_id, rule.last_triggered_at) == (None, None)


async def test_the_answers_do_not_say_that_a_rule_without_a_price_did_not_match(api, session_factory):
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    await a_rule(session_factory, api.user_id, product_id=product_id, **WITHOUT_PRICE["set to 0"])

    (result,) = (await generate_all(api))["results"]
    issues = (await diagnose(api, product_id))["issues"]

    assert result["message"] == "No rule gave a price and no competitor fallback applicable, or price unchanged"
    assert (
        "NO_RECOMMENDATION_GENERATED: No active rule gives a price now, and there is no competitor price to go by"
    ) in issues


@pytest.mark.parametrize("by_rule", [True, False], ids=["the next rule decides", "a competitor's price decides"])
async def test_the_diagnosis_names_the_rules_without_a_price(api, session_factory, store, by_rule):
    """And it stores and applies nothing, whatever decides instead of them (BUG-1039)."""
    api.user_id = await a_merchant(session_factory, **AUTOMATIC | {"auto_approve_max_decrease": Decimal("50.00")})
    product_id = await a_product(session_factory, api.user_id, auto_pricing_enabled=True)
    await a_store_link(session_factory, api.user_id, product_id)
    await a_competitor(session_factory, api.user_id, product_id, current_price=Decimal("30.00"))
    rules = {
        "Free": WITHOUT_PRICE["set to 0"],
        "Nothing left": WITHOUT_PRICE["100 % less"],
        "Too much": WITHOUT_PRICE["more than can be counted in cents"],
        "Inactive": {**WITHOUT_PRICE["set to 0"], "is_active": False},
        "Does not match": {**WITHOUT_PRICE["set to 0"], **ABOVE_HALF},
        **({"Raise it": {"priority": 1}} if by_rule else {}),
    }
    for name, fields in rules.items():
        await a_rule(session_factory, api.user_id, name, product_id=product_id, **{"priority": 2, **fields})

    body = await diagnose(api, product_id)

    assert rules_without_price(body) == without_price(["Free", "Nothing left", "Too much"])
    assert list(body["signals"]["competitor_prices"].values()) == [30.0]
    (found,) = body["recommendations"]
    assert (found["recommended_price"], found["status"]) == ("42.00" if by_rule else "29.40", "preview")
    assert (await stored(session_factory, PriceRecommendation), store.pushed) == ([], [])


async def test_the_diagnosis_shows_the_signals_beside_a_rule_it_cannot_check(app, api, session_factory, caplog):
    """It said that the signals could not be gathered (2026-12-29). The other rules are still checked."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    rival = await a_competitor(session_factory, api.user_id, product_id)
    broken = await a_rule(session_factory, api.user_id, "Broken", product_id=product_id, priority=2)
    await a_rule(session_factory, api.user_id, "Free", product_id=product_id, **WITHOUT_PRICE["set to 0"])
    evaluator = app.generation_routes.RuleEvaluator
    evaluate = evaluator._evaluate_rule

    async def evaluate_rule(self, rule, product, signals):
        if rule.id == broken:
            raise RuntimeError("the text of the exception")
        return await evaluate(self, rule, product, signals)

    with patch.object(evaluator, "_evaluate_rule", evaluate_rule):
        body = await diagnose(api, product_id)

    assert body["signals"]["competitor_prices"] == {str(rival): 38.0}
    assert "RULE_ERROR: Rule 'Broken' could not be checked" in body["issues"]
    assert rules_without_price(body) == without_price(["Free"])
    assert not [issue for issue in body["issues"] if issue.startswith("SIGNAL_ERROR")]
    (line,) = [record.getMessage() for record in caplog.records if "could not be checked" in record.getMessage()]
    assert str(broken) in line and str(product_id) in line and line.endswith("RuntimeError")


@pytest.mark.parametrize(
    "action",
    [
        pytest.param(
            {"action": RuleAction.SET_ABSOLUTE, "action_value": Decimal("40.00")}, id="the price it has already"
        ),
        pytest.param(
            {"action": RuleAction.DECREASE_PERCENT, "min_price": Decimal("40.00")}, id="at its minimum price already"
        ),
    ],
)
async def test_a_rule_that_matches_without_a_new_price_recommends_nothing(api, session_factory, action):
    """The rule is at its goal: a generation recommends nothing, and does not go on to the next rule
    or to a competitor's price. The simulation does not either."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    await a_competitor(session_factory, api.user_id, product_id, current_price=Decimal("30.00"))
    first = await a_rule(session_factory, api.user_id, "First", product_id=product_id, priority=2, **action)
    await a_rule(session_factory, api.user_id, "Second", product_id=product_id, priority=1)

    tested = await run_rule_test(api, first)
    simulated = await simulate(api, product_id)
    generated = await ask(api, "POST", f"/recommendations/generate/{product_id}")

    assert (tested["would_trigger"], tested["calculated_price"], tested["change_percent"]) == (True, None, None)
    assert tested["reason"] == NO_NEW_PRICE
    assert [(rule["rule_name"], rule["calculated_price"]) for rule in simulated["triggered_rules"]] == [
        ("First", None),
        ("Second", "42.00"),
    ]
    assert simulated["triggered_rules"][0]["reason"] == NO_NEW_PRICE
    assert (simulated["best_recommendation"], generated) == (None, None)
    assert rules_without_price(await diagnose(api, product_id)) == set()


@pytest.mark.parametrize(
    "action",
    [
        pytest.param(
            {"action": RuleAction.SET_ABSOLUTE, "action_value": Decimal("40.00"), "min_price": Decimal("30.00")},
            id="a fixed price",
        ),
        pytest.param({}, id="a percentage"),
    ],
)
async def test_a_product_at_zero_gets_no_price(api, session_factory, action):
    """A product can cost 0.00 in its store. No change in percent can be told for it, and a
    generation recommends nothing for it. That is not the rule's fault."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id, current_price=Decimal("0.00"))
    rule_id = await a_rule(session_factory, api.user_id, product_id=product_id, **action)

    tested = await run_rule_test(api, rule_id)
    simulated = await simulate(api, product_id)
    generated = await generate_all(api)

    assert (tested["would_trigger"], tested["calculated_price"], tested["reason"]) == (True, None, NO_NEW_PRICE)
    assert (simulated["rules_triggered"], simulated["best_recommendation"]) == (1, None)
    assert simulated["triggered_rules"][0]["reason"] == NO_NEW_PRICE
    assert (generated["products_checked"], generated["recommendations_created"]) == (1, 0)
    assert rules_without_price(await diagnose(api, product_id)) == set()


async def test_a_test_and_a_simulation_store_and_push_nothing(api, session_factory, store):
    """For a product whose recommendations are applied at once."""
    api.user_id = await a_merchant(session_factory, **AUTOMATIC)
    product_id = await a_product(session_factory, api.user_id, auto_pricing_enabled=True)
    await a_store_link(session_factory, api.user_id, product_id)
    rule_id = await a_rule(session_factory, api.user_id, product_id=product_id)

    with statements(session_factory) as sent:
        tested = await run_rule_test(api, rule_id)
        simulated = await simulate(api, product_id)

    assert (tested["calculated_price"], simulated["best_recommendation"]["recommended_price"]) == ("42.00", 42.0)
    assert [statement for statement in sent if not statement.lstrip().upper().startswith("SELECT")] == []
    assert store.pushed == []
    assert (await stored(session_factory, PriceRecommendation), await stored(session_factory, PriceHistory)) == ([], [])
    (product,) = await stored(session_factory, Product)
    (rule,) = await stored(session_factory, PricingRule)
    assert (product.current_price, rule.last_triggered_at) == (Decimal("40.00"), None)


async def test_another_merchants_rule_or_product_is_not_found(api, session_factory):
    owner = await a_merchant(session_factory)
    product_id = await a_product(session_factory, owner)
    rule_id = await a_rule(session_factory, owner, product_id=product_id)
    api.user_id = await a_merchant(session_factory)
    # No route stores such a rule (the product's owner is checked); its answer would tell the price.
    own_rule = await a_rule(session_factory, api.user_id, product_id=product_id)

    answers = {
        "their rule": await api.client.post(f"/api/v1/pricing/rules/{rule_id}/test"),
        "their product": await api.client.post("/api/v1/pricing/simulate", json={"product_id": str(product_id)}),
        "own rule for their product": await api.client.post(f"/api/v1/pricing/rules/{own_rule}/test"),
    }

    assert {name: (answer.status_code, answer.json()) for name, answer in answers.items()} == {
        "their rule": (404, {"detail": "Rule not found"}),
        "their product": (404, {"detail": "Product not found"}),
        "own rule for their product": (404, {"detail": "Product not found"}),
    }


@pytest.mark.parametrize(("price", "matches"), [("1e-400", False), ("0.01", True)])
async def test_a_made_up_price_too_small_to_count_is_no_competitors_price(api, session_factory, price, matches):
    """1e-400 is above 0 and 0 as a float: the rule test divided by it and answered 500 (2026-12-31)."""
    api.user_id = await a_merchant(session_factory)
    product_id = await a_product(session_factory, api.user_id)
    rule = await a_rule(session_factory, api.user_id, product_id=product_id, **COMPETITIVE, price_position="above")

    body = await run_rule_test(api, rule, competitor_prices={str(uuid4()): price})

    assert body["would_trigger"] is matches
