"""
Pricing rules (2026-12-24): a rule does what the merchant set in the form.

Found by reading the form, the routes and the engine side by side. A rule saved as Inactive was
active. An edit could not change the product or the rule type and still said "Rule updated". Numbers
past the column's range and all seven days answered 503. "Match competitor" and "Undercut" with "Any"
competitor, the form's default, never gave a price, and "Undercut" ignored the merchant's percentage.
"Price Position" was stored and never looked at. A rule for several products recommended a price for
one of them per cooldown. Reasons read "0 mentions".

The real routes and the real evaluator on a real AsyncSession (in-memory SQLite with its foreign keys
switched on), the application modules on the real core.config, as in tests/test_r3b_rule_deletion.py.
"""

import contextlib
import importlib
import importlib.machinery
import importlib.util
import sys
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
from sqlalchemy import event, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

from models.competitor import Competitor
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.user import User
from tests.hourly_run import run_hourly

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

# The first test pays for importing the models, the database layer and the routes.
pytestmark = pytest.mark.timeout(180)

PRICING_ROUTES = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "pricing"
# Loaded as this package, without api/v1/routes/__init__.py (which imports every router).
ROUTES_PACKAGE = "r3b_pricing_rules_tests_pricing_routes"
TABLES = [
    model.__table__
    for model in (User, Product, Competitor, PricingRule, PricingSettings, PriceRecommendation, RecommendationOutcome)
]


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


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
    """The rules and simulation routes and the pricing services, on freshly imported application modules."""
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
            routes=importlib.import_module(f"{ROUTES_PACKAGE}.rules"),
            simulation=importlib.import_module(f"{ROUTES_PACKAGE}.simulation"),
            settings=importlib.import_module(f"{ROUTES_PACKAGE}.settings"),
            outcomes=importlib.import_module(f"{ROUTES_PACKAGE}.outcomes"),
            evaluator=importlib.import_module("services.pricing.rule_evaluator"),
            helpers=importlib.import_module("services.pricing.recommendation_helpers"),
            service=importlib.import_module("services.pricing.recommendation_service"),
            pricing_tasks=importlib.import_module("workers.tasks.pricing_tasks"),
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

    @event.listens_for(engine.sync_engine, "connect")
    def _foreign_keys_on(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def api(app, session_factory):
    """The rules routes on the test database, signed in as a merchant with two products."""
    signed_in = SimpleNamespace(client=None, user_id=await a_merchant(session_factory))
    signed_in.products = [await a_product(session_factory, signed_in.user_id) for _ in range(2)]

    async def request_session():
        async with session_factory() as session:
            yield session

    async def current_user(db: AsyncSession = Depends(app.session.get_session)):
        return await db.get(User, signed_in.user_id)

    application = FastAPI()
    application.state.limiter = app.rate_limit.limiter
    application.include_router(app.routes.router, prefix="/api/v1/pricing")
    application.dependency_overrides[app.session.get_session] = request_session
    application.dependency_overrides[app.deps.get_current_user] = current_user
    app.rate_limit.limiter.reset()
    transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.actualprice.test") as client:
        signed_in.client = client
        yield signed_in
    app.rate_limit.limiter.reset()


async def a_merchant(session_factory) -> UUID:
    name = f"owner-{uuid4().hex[:8]}"
    user = User(id=uuid4(), email=f"{name}@example.com", username=name, hashed_password="x", is_active=True)
    async with session_factory() as db:
        db.add(user)
        await db.commit()
    return user.id


async def a_product(session_factory, user_id: UUID, **values) -> Product:
    now = datetime.now(UTC)
    fields = {"name": "Serum", "current_price": Decimal("40.00"), "base_price": Decimal("40.00"), **values}
    product = Product(id=uuid4(), user_id=user_id, created_at=now, updated_at=now, **fields)
    async with session_factory() as db:
        db.add(product)
        await db.commit()
    return product


async def a_competitor(session_factory, user_id: UUID) -> UUID:
    competitor = Competitor(
        id=uuid4(), user_id=user_id, name="Rival", website="https://rival.example", created_at=datetime.now(UTC)
    )
    async with session_factory() as db:
        db.add(competitor)
        await db.commit()
    return competitor.id


async def a_stored_rule(session_factory, user_id: UUID, **values) -> UUID:
    """A row as it is in the database, also one the routes would refuse today."""
    fields = {
        "id": uuid4(),
        "applies_to_all_products": True,
        "name": "Stored",
        "rule_type": RuleType.TIME_BASED,
        "action": RuleAction.INCREASE_PERCENT,
        "action_value": Decimal("5"),
        "created_at": datetime.now(UTC),
        **values,
    }
    rule = PricingRule(user_id=user_id, **fields)
    async with session_factory() as db:
        db.add(rule)
        await db.commit()
    return rule.id


async def stored(session_factory, rule_id) -> PricingRule:
    async with session_factory() as db:
        return await db.get(PricingRule, UUID(str(rule_id)))


def body(**values) -> dict:
    """What the form sends for a new sentiment rule, with `values` instead of or beside its own."""
    return {
        "applies_to_all_products": True,
        "name": "Cheer up",
        "rule_type": "sentiment_threshold",
        "sentiment_threshold": 0.5,
        "sentiment_direction": "above",
        "action": "increase_percent",
        "action_value": "5",
        **values,
    }


async def create(api, **values):
    return await api.client.post("/api/v1/pricing/rules", json=body(**values))


async def change(api, rule_id, **values):
    return await api.client.patch(f"/api/v1/pricing/rules/{rule_id}", json=values)


# ── The routes: what is saved ────────────────────────────────────────────────────────────────────


async def test_a_rule_created_inactive_is_inactive(api, session_factory):
    answer = await create(api, is_active=False)

    assert answer.status_code == 201, answer.text
    assert answer.json()["is_active"] is False
    assert (await stored(session_factory, answer.json()["id"])).is_active is False
    assert (await create(api)).json()["is_active"] is True


async def test_an_edit_can_move_a_rule_from_all_products_to_one(api, session_factory):
    rule_id = (await create(api)).json()["id"]
    first, second = api.products

    answer = await change(api, rule_id, applies_to_all_products=False, product_id=str(second.id))

    assert answer.status_code == 200, answer.text
    assert answer.json()["product_id"] == str(second.id)
    rule = await stored(session_factory, rule_id)
    assert [rule.applies_to_product(p.id, p.category) for p in (first, second)] == [False, True]


async def test_an_edit_can_change_the_rule_type(api, session_factory):
    rule_id = (await create(api)).json()["id"]

    answer = await change(api, rule_id, rule_type="volume_surge", volume_threshold=300, sentiment_threshold=None)

    assert answer.status_code == 200, answer.text
    rule = await stored(session_factory, rule_id)
    assert (rule.rule_type, rule.volume_threshold, rule.sentiment_threshold) == ("volume_surge", 300, None)


async def test_an_edit_can_clear_a_limit(api, session_factory):
    rule_id = (await create(api, min_price="10", max_price="90", description="Old")).json()["id"]

    answer = await change(api, rule_id, min_price=None, max_price=None, description=None)

    assert answer.status_code == 200, answer.text
    rule = await stored(session_factory, rule_id)
    assert (rule.min_price, rule.max_price, rule.description) == (None, None, None)


@pytest.mark.parametrize("whose", ["another merchant's", "nobody's"])
async def test_a_rule_names_only_the_merchants_own_products_and_competitors(api, session_factory, whose):
    stranger = await a_merchant(session_factory)
    product_id = competitor_id = str(uuid4())
    if whose == "another merchant's":
        product_id = str((await a_product(session_factory, stranger)).id)
        competitor_id = str(await a_competitor(session_factory, stranger))
    rule_id = (await create(api)).json()["id"]
    own = str(api.products[0].id)

    for send in (lambda **v: create(api, **v), lambda **v: change(api, rule_id, **v)):
        one = await send(applies_to_all_products=False, product_id=product_id)
        assert (one.status_code, one.json()["detail"]) == (404, "Product not found")
        several = await send(applies_to_all_products=False, applies_to_products=[own, product_id])
        assert (several.status_code, several.json()["detail"]) == (404, f"Product {product_id} not found")
        rival = await send(competitor_id=competitor_id)
        assert (rival.status_code, rival.json()["detail"]) == (404, "Competitor not found")
    assert (await stored(session_factory, rule_id)).applies_to_all_products is True


async def test_a_product_that_is_gone_does_not_block_an_edit(api, session_factory):
    """The form sends the rule's whole product list with every edit."""
    gone, own = str(uuid4()), str(api.products[0].id)
    rule_id = await a_stored_rule(
        session_factory, api.user_id, applies_to_all_products=False, applies_to_products=[gone, own]
    )

    answer = await change(api, rule_id, name="Renamed", applies_to_products=[gone, own])

    assert answer.status_code == 200, answer.text


async def test_product_ids_are_stored_as_the_evaluator_compares_them(api, session_factory):
    own = api.products[0].id

    answer = await create(api, applies_to_all_products=False, applies_to_products=[str(own).upper(), own.hex])

    assert answer.status_code == 201, answer.text
    assert (await stored(session_factory, answer.json()["id"])).applies_to_products == [str(own)]


async def test_a_long_list_of_products_is_read_in_parts(app, api, session_factory):
    own = [str(product.id) for product in api.products]
    not_own = str(uuid4())

    with patch.object(app.routes, "_PRODUCTS_PER_QUERY", 1):
        named = await create(api, applies_to_all_products=False, applies_to_products=own)
        refused = await create(api, applies_to_all_products=False, applies_to_products=[*own, not_own])

    assert named.status_code == 201, named.text
    assert (refused.status_code, refused.json()["detail"]) == (404, f"Product {not_own} not found")


async def test_a_rule_keeps_a_scope(api, session_factory):
    assert (await create(api, applies_to_all_products=False)).status_code == 400
    rule_id = (await create(api)).json()["id"]

    answer = await change(api, rule_id, applies_to_all_products=False)

    assert (answer.status_code, answer.json()["detail"]) == (400, "Must specify product scope")
    assert (await stored(session_factory, rule_id)).applies_to_all_products is True


async def test_a_rule_stored_without_a_scope_can_be_renamed_but_not_switched_on(api, session_factory):
    rule_id = await a_stored_rule(session_factory, api.user_id, applies_to_all_products=False, is_active=False)

    assert (await change(api, rule_id, name="For nothing")).status_code == 200
    refused = await change(api, rule_id, is_active=True)
    with_one = await change(api, rule_id, is_active=True, product_id=str(api.products[0].id))

    assert (refused.status_code, refused.json()["detail"]) == (400, "Must specify product scope")
    assert (with_one.status_code, with_one.json()["is_active"]) == (200, True)


async def test_an_edit_and_a_deletion_lock_the_rule(api, session_factory):
    """
    Two edits at once could each find the other's half of a pair as it was (a minimum above the
    maximum), and a recommendation could name a rule that is being deleted. SQLite has no row locks:
    this reads the statements as PostgreSQL would get them.
    """
    rule_id = (await create(api)).json()["id"]
    read = []

    def record(execution):
        if execution.is_select and "FROM pricing_rules" in str(execution.statement):
            read.append(str(execution.statement.compile(dialect=postgresql.dialect())))

    event.listen(Session, "do_orm_execute", record)
    try:
        edited = await change(api, rule_id, name="Renamed")
        by_the_edit = len(read)
        deleted = await api.client.delete(f"/api/v1/pricing/rules/{rule_id}")
    finally:
        event.remove(Session, "do_orm_execute", record)

    assert (edited.status_code, deleted.status_code) == (200, 204)
    for first in (read[0], read[by_the_edit]):
        assert "FOR UPDATE" in first


# ── The routes: values that cannot be stored or cannot work ──────────────────────────────────────

TOO_BIG = 2**31  # one more than an INTEGER column holds

REFUSED = [
    ("name", ""),
    ("name", "   "),
    ("name", "x" * 101),
    ("description", "x" * 501),
    ("priority", 101),
    ("priority", -1),
    ("cooldown_hours", TOO_BIG),
    ("cooldown_hours", -1),
    ("volume_threshold", TOO_BIG),
    ("volume_threshold", 0),
    ("volume_window_hours", TOO_BIG),
    ("viral_threshold_reach", TOO_BIG),
    ("viral_threshold_engagement", TOO_BIG),
    ("viral_sentiment_min", 2),
    ("sentiment_threshold", 7),
    ("sentiment_direction", "sideways"),
    ("price_position", "somewhere"),
    ("competitor_margin_percent", 100),
    ("time_days", "someday"),
    ("time_start", "9 o'clock"),
    ("time_end", "24:00"),
    ("min_price", 0),
    ("max_price", 1e12),
    ("max_change_percent", 0),
    ("max_change_percent", 101),
    ("applies_to_products", ["not-an-id"]),
    ("applies_to_categories", ["x" * 101]),
]


@pytest.mark.parametrize(("field", "value"), REFUSED)
async def test_a_value_the_rule_cannot_have_is_refused_by_name(api, field, value):
    rule_id = (await create(api)).json()["id"]

    for answer in (await create(api, **{field: value}), await change(api, rule_id, **{field: value})):
        assert answer.status_code == 422, answer.text
        assert answer.json()["detail"][0]["loc"][1] == field


NUMBERS = [
    "sentiment_threshold",
    "competitor_margin_percent",
    "viral_sentiment_min",
    "action_value",
    "min_price",
    "max_price",
    "max_change_percent",
]
# One decimal place more than a NUMERIC column holds.
TOO_FINE = {"a tiny number": "1e-16384", "zeros at the end": "0.5" + "0" * 16_383}


@pytest.mark.parametrize("spelling", TOO_FINE)
@pytest.mark.parametrize("field", NUMBERS)
async def test_a_number_finer_than_its_column_is_refused_by_name(api, field, spelling):
    """PostgreSQL refused it at the commit (503). SQLite, here, takes it."""
    rule_id = (await create(api)).json()["id"]
    values = {field: TOO_FINE[spelling]}

    for answer in (await create(api, **values), await change(api, rule_id, **values)):
        assert answer.status_code == 422, answer.text
        assert answer.json()["detail"][0]["loc"] == ["body", field]
        assert answer.json()["detail"][0]["msg"] == "Value error, Use at most 16383 decimal places"


@pytest.mark.parametrize("field", NUMBERS)
async def test_every_number_a_browser_sends_or_a_rule_can_hold_is_taken(api, field):
    """A browser's numbers have up to 324 decimal places; the last one is as fine as the column."""
    rule_id = (await create(api)).json()["id"]

    for value in (0.30000000000000004, 1e-25, 5e-324, "0.005", "1e-16383"):
        assert (await create(api, **{field: value})).status_code == 201, value
        assert (await change(api, rule_id, **{field: value})).status_code == 200, value


@pytest.mark.parametrize(
    "field",
    [
        "applies_to_all_products",
        "name",
        "is_active",
        "priority",
        "rule_type",
        "action",
        "action_value",
        "max_change_percent",
        "cooldown_hours",
    ],
)
async def test_an_edit_cannot_empty_what_every_rule_has(api, field):
    rule_id = (await create(api)).json()["id"]

    answer = await change(api, rule_id, **{field: None})

    assert answer.status_code == 422, answer.text
    assert answer.json()["detail"][0]["loc"] == ["body", field]


TOGETHER = [
    ({"action_value": "0"}, "percentage above 0"),
    ({"action_value": "-5"}, "percentage above 0"),
    ({"action_value": "101"}, "at most 100"),
    ({"action": "decrease_percent", "action_value": "100"}, "below 100"),
    ({"action": "undercut_competitor", "action_value": "0"}, "percentage above 0"),
    ({"action": "set_absolute", "action_value": "0"}, "price above 0"),
    ({"action": "set_absolute", "action_value": "1e12"}, "at most 99999999.99"),
    ({"action": "match_competitor", "action_value": "1e1000000"}, "at most 99999999.99"),
    (
        {"action": "undercut_competitor", "competitor_margin_percent": "5", "action_value": "-1e12"},
        "at most 99999999.99",
    ),
    ({"min_price": "50", "max_price": "40"}, "minimum price"),
    ({"sentiment_threshold": None}, "sentiment threshold"),
    ({"time_start": "09:00"}, "start and an end time"),
    ({"rule_type": "viral_detection", "viral_threshold_reach": 5000}, "votes and comments"),  # BUG-735
]


@pytest.mark.parametrize(("values", "text"), TOGETHER)
async def test_values_that_cannot_work_together_are_refused_in_words(api, values, text):
    rule_id = (await create(api)).json()["id"]

    for answer in (await create(api, **values), await change(api, rule_id, **values)):
        assert answer.status_code == 422, answer.text
        assert text in answer.json()["detail"]


async def test_a_stored_rule_that_cannot_work_can_be_renamed_and_switched_off_but_not_on(api, session_factory):
    rule_id = await a_stored_rule(session_factory, api.user_id, action_value=Decimal("0"), is_active=True)

    assert (await change(api, rule_id, name="Broken")).status_code == 200
    assert (await change(api, rule_id, is_active=False)).status_code == 200
    refused = await change(api, rule_id, is_active=True)

    assert refused.status_code == 422, refused.text
    assert "percentage above 0" in refused.json()["detail"]
    rule = await stored(session_factory, rule_id)
    assert (rule.name, rule.is_active) == ("Broken", False)


async def test_a_rule_that_asks_for_a_reach_is_told_to_leave_it_empty(api, session_factory):
    """BUG-735: votes and comments beside the stored reach would be stored, and the rule would still never act."""
    rule_id = await a_stored_rule(
        session_factory, api.user_id, rule_type=RuleType.VIRAL_DETECTION, viral_threshold_reach=5000
    )

    refused = await change(api, rule_id, viral_threshold_engagement=300)
    assert (refused.status_code, "Leave the reach empty" in refused.json()["detail"]) == (422, True)

    accepted = await change(api, rule_id, viral_threshold_engagement=300, viral_threshold_reach=None)
    assert accepted.status_code == 200, accepted.text
    rule = await stored(session_factory, rule_id)
    assert (rule.viral_threshold_reach, rule.viral_threshold_engagement) == (None, 300)


@pytest.mark.parametrize("hour", ["time_start", "time_end"])
async def test_a_rule_stored_with_one_hour_alone_can_be_switched_on_and_edited(api, session_factory, hour):
    """The API took one until 2026-12-24. The engine looks at the hours only when there are both, and
    neither the form nor the switch in the list has them, so nobody could repair the rule there."""
    rule_id = await a_stored_rule(session_factory, api.user_id, is_active=False, **{hour: "09:00"})

    assert (await change(api, rule_id, is_active=True)).status_code == 200
    assert (await change(api, rule_id, action_value="7")).status_code == 200
    # An edit of the hours leaves both or none.
    refused = await change(api, rule_id, **{hour: "10:00"})
    assert (refused.status_code, "start and an end time" in refused.json()["detail"]) == (422, True)
    assert (await change(api, rule_id, time_start="09:00", time_end="17:00")).status_code == 200


@pytest.mark.parametrize(
    ("sent", "kept"),
    [
        ("Monday, friday", "monday,friday"),
        ("fri,Mon", "monday,friday"),
        ("monday, tuesday, wednesday, thursday, friday, saturday, sunday", None),
        ("", None),
        ("monday,tuesday,wednesday,thursday,friday,saturday", "monday,tuesday,wednesday,thursday,friday,saturday"),
    ],
)
async def test_days_are_stored_so_that_they_fit_and_match(api, session_factory, sent, kept):
    answer = await create(api, rule_type="time_based", sentiment_threshold=None, time_days=sent)

    assert answer.status_code == 201, answer.text
    assert (await stored(session_factory, answer.json()["id"])).time_days == kept
    assert kept is None or len(kept) <= 50  # the column's length


# ── The cooldown counts per product ──────────────────────────────────────────────────────────────


async def a_recommendation(session_factory, rule_id: UUID, product: Product, *, hours_ago: float) -> None:
    """One the rule made for the product `hours_ago`, and the rule's own time of it."""
    when = datetime.now(UTC) - timedelta(hours=hours_ago)
    async with session_factory() as db:
        db.add(
            PriceRecommendation(
                id=uuid4(),
                user_id=product.user_id,
                product_id=product.id,
                triggered_rule_id=rule_id,
                current_price=Decimal("40.00"),
                recommended_price=Decimal("42.00"),
                change_percent=Decimal("5.00"),
                confidence_score=Decimal("0.90"),
                reasoning="The rule triggered",
                status=RecommendationStatus.REJECTED,
                valid_until=when,
                created_at=when,
            )
        )
        rule = await db.get(PricingRule, rule_id)
        rule.last_triggered_at = when
        await db.commit()


async def matching(app, session_factory, product: Product, **signals) -> UUID | None:
    async with session_factory() as db:
        rule, _details = await app.evaluator.RuleEvaluator(db).find_matching_rule(
            product, product.user_id, app.evaluator.MarketSignals(**signals)
        )
        return rule.id if rule else None


async def test_a_rule_for_all_products_waits_only_for_the_product_it_had(app, api, session_factory):
    first, second = api.products
    rule_id = await a_stored_rule(session_factory, api.user_id, cooldown_hours=24)
    await a_recommendation(session_factory, rule_id, first, hours_ago=1)

    assert await matching(app, session_factory, first) is None
    assert await matching(app, session_factory, second) == rule_id


async def test_after_the_cooldown_the_product_gets_the_rule_again(app, api, session_factory):
    first, second = api.products
    rule_id = await a_stored_rule(session_factory, api.user_id, cooldown_hours=24)
    await a_recommendation(session_factory, rule_id, first, hours_ago=25)
    await a_recommendation(session_factory, rule_id, second, hours_ago=1)

    assert await matching(app, session_factory, first) == rule_id
    assert await matching(app, session_factory, second) is None


async def test_an_endless_cooldown_stored_before_the_bound_does_not_fail(app, api, session_factory):
    rule_id = await a_stored_rule(session_factory, api.user_id, cooldown_hours=2**31 - 1)
    await a_recommendation(session_factory, rule_id, api.products[0], hours_ago=1)

    assert await matching(app, session_factory, api.products[0]) is None


async def test_a_rule_changed_during_the_hourly_run_counts_for_the_products_that_follow(app, api, session_factory):
    """The merchant's job reads the rules at its start, and a session gives a row it holds as it first read it."""
    rule_id = await a_stored_rule(session_factory, api.user_id)
    read = []

    class Generation:
        def __init__(self, db):
            self.db = db

        async def generate_recommendation(self, product, user_id, requested_by_merchant=False):
            (rule,) = await app.evaluator.RuleEvaluator(self.db).get_active_rules(product.id, user_id)
            read.append(rule.action_value)
            async with session_factory() as merchants_session:
                (await merchants_session.get(PricingRule, rule_id)).action_value = Decimal("9.00")
                await merchants_session.commit()

        async def expire_old_recommendations(self):
            return 0

    with (
        patch.object(app.pricing_tasks, "get_task_session_maker", lambda: session_factory),
        patch.object(app.pricing_tasks, "RecommendationService", Generation),
        patch.object(app.pricing_tasks.ApprovalService, "process_auto_approvals", AsyncMock(return_value=[])),
    ):
        done = await run_hourly(app.pricing_tasks)

    assert (done["products_checked"], done["errors"], read) == (2, 0, [Decimal("5.00"), Decimal("9.00")])


async def test_of_two_rules_with_the_same_priority_the_newer_one_counts(app, api, session_factory):
    """The first in the merchant's list, for every product. The form gives every rule priority 10."""
    now = datetime.now(UTC)
    for days_old in (3, 1, 2):
        await a_stored_rule(
            session_factory, api.user_id, name=f"{days_old}", priority=10, created_at=now - timedelta(days=days_old)
        )
    listed = (await api.client.get("/api/v1/pricing/rules")).json()["items"]

    found = [str(await matching(app, session_factory, product)) for product in api.products]

    assert [rule["name"] for rule in listed] == ["1", "2", "3"]
    assert found == [listed[0]["id"]] * 2


async def test_of_two_rules_made_at_the_same_moment_the_smaller_id_counts(app, api, session_factory):
    """Not the one the database happens to give first."""
    now, smaller, larger = datetime.now(UTC), UUID(int=1), UUID(int=2)
    for rule_id in (larger, smaller):
        await a_stored_rule(session_factory, api.user_id, id=rule_id, priority=10, created_at=now)
    listed = (await api.client.get("/api/v1/pricing/rules")).json()["items"]

    assert await matching(app, session_factory, api.products[0]) == smaller
    assert [rule["id"] for rule in listed] == [str(smaller), str(larger)]


# ── Conditions ───────────────────────────────────────────────────────────────────────────────────

RIVAL, OTHER = uuid4(), uuid4()


@pytest.mark.parametrize(
    ("position", "rival_price", "matches"),
    [
        ("below", "50.00", True),
        ("below", "40.20", False),
        ("below", "30.00", False),
        ("match", "40.20", True),
        ("match", "50.00", False),
        ("above", "30.00", True),
        ("above", "50.00", False),
        (None, "50.00", True),
        (None, "30.00", True),
    ],
)
async def test_the_price_position_is_a_condition(app, api, session_factory, position, rival_price, matches):
    """The product costs 40.00; within 1 % of the competitor's price counts as the same."""
    rule_id = await a_stored_rule(
        session_factory, api.user_id, rule_type=RuleType.COMPETITOR_RELATIVE, price_position=position
    )

    found = await matching(app, session_factory, api.products[0], competitor_prices={RIVAL: Decimal(rival_price)})

    assert found == (rule_id if matches else None)


@pytest.mark.parametrize("action", [RuleAction.MATCH_COMPETITOR, RuleAction.UNDERCUT_COMPETITOR])
async def test_matching_and_undercutting_name_the_price_themselves(app, api, session_factory, action):
    """Rules saved by the form's old default carry "below" without the merchant having chosen it."""
    rule_id = await a_stored_rule(
        session_factory,
        api.user_id,
        rule_type=RuleType.COMPETITOR_RELATIVE,
        price_position="below",
        action=action,
    )

    found = await matching(app, session_factory, api.products[0], competitor_prices={RIVAL: Decimal("30.00")})

    assert found == rule_id


async def test_a_competitor_price_of_zero_is_no_price(app, api, session_factory):
    await a_stored_rule(session_factory, api.user_id, rule_type=RuleType.COMPETITOR_RELATIVE)

    found = await matching(app, session_factory, api.products[0], competitor_prices={RIVAL: Decimal("0.00")})

    assert found is None


# What the form of before 2026-12-24 saved: "below" with every competitor rule, whatever the merchant
# did, and for an undercut the number of its field "Action Value (e.g., 29.99)". The engine looked at
# neither: the position held no rule back, and an undercut without a margin went by 5 %.
OLD_FORM = {
    "rule_type": RuleType.COMPETITOR_RELATIVE,
    "price_position": "below",
    "created_at": datetime(2026, 11, 2, 9, tzinfo=UTC),
    "updated_at": datetime(2026, 12, 23, 23, 59, tzinfo=UTC),
}


@pytest.mark.parametrize("action", [RuleAction.INCREASE_PERCENT, RuleAction.DECREASE_PERCENT, RuleAction.SET_ABSOLUTE])
async def test_the_position_the_old_form_sent_holds_no_rule_back(app, api, session_factory, action):
    rule_id = await a_stored_rule(session_factory, api.user_id, **OLD_FORM, action=action)

    for rival_price in ("30.00", "40.20", "50.00"):
        found = await matching(app, session_factory, api.products[0], competitor_prices={RIVAL: Decimal(rival_price)})
        assert found == rule_id, rival_price


async def test_a_rule_of_the_old_form_is_shown_as_it_works_and_stays_so_through_an_edit(app, api, session_factory):
    """Renamed, or switched off and on in the list (the request names nothing else)."""
    rules = {
        await a_stored_rule(
            session_factory, api.user_id, **OLD_FORM, action=action, action_value=Decimal("29.99")
        ): value
        for action, value in ((RuleAction.UNDERCUT_COMPETITOR, "5.00"), (RuleAction.DECREASE_PERCENT, "29.99"))
    }
    listed = {rule["id"]: rule for rule in (await api.client.get("/api/v1/pricing/rules")).json()["items"]}

    for rule_id, value in rules.items():
        shown = (await api.client.get(f"/api/v1/pricing/rules/{rule_id}")).json()
        for answer in (shown, listed[str(rule_id)]):
            assert (answer["price_position"], answer["action_value"]) == (None, value)

        for edit in ({"name": "Renamed"}, {"is_active": False}, {"is_active": True}):
            assert (await change(api, rule_id, **edit)).status_code == 200
        rule = await stored(session_factory, rule_id)
        assert (rule.price_position, rule.action_value) == (None, Decimal(value))


async def test_a_rule_without_the_time_of_its_last_save_goes_by_its_creation(api, session_factory):
    """The column can be empty."""
    undercut = {**OLD_FORM, "action": RuleAction.UNDERCUT_COMPETITOR, "action_value": Decimal("29.99")}
    since = {**undercut, "created_at": datetime(2026, 12, 24, tzinfo=UTC)}
    rules = [await a_stored_rule(session_factory, api.user_id, **values) for values in (undercut, since)]
    async with session_factory() as db:
        await db.execute(update(PricingRule).values(updated_at=None))  # the model puts now for a None
        await db.commit()

    shown = [(await api.client.get(f"/api/v1/pricing/rules/{rule_id}")).json() for rule_id in rules]

    assert [rule["updated_at"] for rule in shown] == [None, None]
    assert [(rule["price_position"], rule["action_value"]) for rule in shown] == [(None, "5.00"), ("below", "29.99")]


async def test_what_is_chosen_for_a_rule_of_the_old_form_counts_from_then_on(app, api, session_factory):
    rule_id = await a_stored_rule(session_factory, api.user_id, **OLD_FORM)
    undercut_id = await a_stored_rule(session_factory, api.user_id, **OLD_FORM, action=RuleAction.UNDERCUT_COMPETITOR)

    positioned = await change(api, rule_id, price_position="below")
    undercut = await change(api, undercut_id, action_value="10", is_active=False)

    assert (positioned.json()["price_position"], undercut.json()["action_value"]) == ("below", "10.00")
    product, rival_price = api.products[0], Decimal("30.00")
    assert await matching(app, session_factory, product, competitor_prices={RIVAL: rival_price}) is None
    signals = app.evaluator.MarketSignals(competitor_prices={RIVAL: rival_price})
    rule = await stored(session_factory, undercut_id)
    assert app.helpers.PriceCalculator.calculate_new_price(product, rule, signals) == Decimal("27.00")


async def test_an_undercut_of_the_old_form_goes_by_5_percent_once_its_margin_is_emptied(api, session_factory):
    """The value beside the margin never counted, as without one."""
    rule_id = await a_stored_rule(
        session_factory,
        api.user_id,
        **OLD_FORM,
        action=RuleAction.UNDERCUT_COMPETITOR,
        action_value=Decimal("29.99"),
        competitor_margin_percent=Decimal("8"),
    )

    emptied = (await change(api, rule_id, competitor_margin_percent=None)).json()

    assert (emptied["competitor_margin_percent"], emptied["action_value"]) == (None, "5.00")


def at(app, moment: datetime):
    class StoppedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment if tz else moment.replace(tzinfo=None)

    return patch.object(app.evaluator, "datetime", StoppedClock)


MONDAY = datetime(2026, 12, 21, tzinfo=UTC)


@pytest.mark.parametrize(
    ("hour", "days", "start", "end", "matches"),
    [
        (23, None, "22:00", "06:00", True),
        (5, None, "22:00", "06:00", True),
        (12, None, "22:00", "06:00", False),
        (12, None, "09:00", "17:00", True),
        (18, None, "09:00", "17:00", False),
        (12, "Mon, Fri", None, None, True),
        (12, "Tue", None, None, False),
        (12, "monday,friday", None, None, True),
    ],
)
async def test_hours_and_days(app, api, session_factory, hour, days, start, end, matches):
    rule_id = await a_stored_rule(session_factory, api.user_id, time_days=days, time_start=start, time_end=end)

    with at(app, MONDAY.replace(hour=hour)):
        found = await matching(app, session_factory, api.products[0])

    assert found == (rule_id if matches else None)


@pytest.mark.parametrize(
    ("day", "hour", "matches"),
    [("Fri", 2, False), ("Fri", 12, False), ("Fri", 23, True), ("Sat", 2, True), ("Sat", 23, False)],
)
async def test_the_hours_after_midnight_belong_to_the_day_before(app, api, session_factory, day, hour, matches):
    """A rule for Friday, 22:00 to 06:00."""
    rule_id = await a_stored_rule(
        session_factory, api.user_id, time_days="friday", time_start="22:00", time_end="06:00"
    )
    moment = MONDAY.replace(hour=hour) + timedelta(days={"Fri": 4, "Sat": 5}[day])
    assert moment.strftime("%a") == day

    with at(app, moment):
        found = await matching(app, session_factory, api.products[0])

    assert found == (rule_id if matches else None)


async def test_a_minimum_sentiment_of_zero_counts(app, api, session_factory):
    rule_id = await a_stored_rule(
        session_factory, api.user_id, rule_type=RuleType.VIRAL_DETECTION, viral_sentiment_min=Decimal("0")
    )
    viral = {"viral_detected": True, "viral_reach": 5000}

    assert await matching(app, session_factory, api.products[0], viral_sentiment=Decimal("-0.4"), **viral) is None
    assert await matching(app, session_factory, api.products[0], viral_sentiment=Decimal("0.4"), **viral) == rule_id


# ── The price and its reason ─────────────────────────────────────────────────────────────────────


def a_rule(**values) -> PricingRule:
    fields = {
        "name": "Rule",
        "rule_type": RuleType.COMPETITOR_RELATIVE,
        "action": RuleAction.MATCH_COMPETITOR,
        "action_value": Decimal("0"),
        "max_change_percent": Decimal("15"),
        **values,
    }
    return PricingRule(id=uuid4(), user_id=uuid4(), **fields)


PRICES = {RIVAL: Decimal("38.00"), OTHER: Decimal("36.00")}


@pytest.mark.parametrize(
    ("rule", "matched", "price"),
    [
        ({}, None, "36.00"),
        ({"competitor_id": RIVAL}, None, "38.00"),
        ({"competitor_id": uuid4()}, str(RIVAL), "38.00"),
        ({"competitor_id": uuid4()}, None, None),
        ({"action": RuleAction.UNDERCUT_COMPETITOR, "action_value": Decimal("10")}, None, "32.40"),
        (
            {
                "action": RuleAction.UNDERCUT_COMPETITOR,
                "action_value": Decimal("10"),
                "competitor_margin_percent": Decimal("50"),
            },
            None,
            "18.00",
        ),
        ({"action": RuleAction.UNDERCUT_COMPETITOR}, None, "34.20"),
        ({"action": RuleAction.UNDERCUT_COMPETITOR, "action_value": Decimal("100")}, None, None),
        ({"action": RuleAction.UNDERCUT_COMPETITOR, "competitor_margin_percent": Decimal("150")}, None, None),
        ({**OLD_FORM, "action": RuleAction.UNDERCUT_COMPETITOR, "action_value": Decimal("29.99")}, None, "34.20"),
        (
            {
                **OLD_FORM,
                "action": RuleAction.UNDERCUT_COMPETITOR,
                "action_value": Decimal("29.99"),
                "competitor_margin_percent": Decimal("50"),
            },
            None,
            "18.00",
        ),
    ],
    ids=[
        "any",
        "the rule's",
        "matched by name",
        "without a price",
        "undercut",
        "undercut by margin",
        "undercut by 5",
        "undercut by all of it",
        "undercut by a margin above that",
        "undercut of the old form",
        "undercut of the old form by margin",
    ],
)
def test_the_price_comes_from_the_competitor_that_matched(app, rule, matched, price):
    signals = app.evaluator.MarketSignals(competitor_prices=PRICES)
    details = {"competitor_id": matched} if matched else None

    found = app.helpers.PriceCalculator.calculate_new_price(
        Product(name="Serum", current_price=Decimal("40.00")), a_rule(**rule), signals, details
    )

    assert found == (None if price is None else Decimal(price))


@pytest.mark.parametrize(
    ("prices", "price"),
    [({RIVAL: Decimal("0.00"), OTHER: Decimal("36.00")}, Decimal("36.00")), ({RIVAL: Decimal("0.00")}, None)],
    ids=["another has a price", "nobody has one"],
)
def test_a_competitor_price_of_zero_is_not_matched(app, prices, price):
    """By a time rule, for which the evaluator does not look at the prices."""
    found = app.helpers.PriceCalculator.calculate_new_price(
        Product(name="Serum", current_price=Decimal("40.00")),
        a_rule(rule_type=RuleType.TIME_BASED),
        app.evaluator.MarketSignals(competitor_prices=prices),
        {"rule_type": "time_based"},
    )

    assert found == price


NOTHING_TO_RECOMMEND = {
    "at the rule's own minimum": (
        "40.00",
        {"action": RuleAction.DECREASE_PERCENT, "action_value": Decimal("5"), "min_price": Decimal("40.00")},
    ),
    "a product without a price": ("0.00", {"action": RuleAction.SET_ABSOLUTE, "action_value": Decimal("40.00")}),
    # 1 % of 0.40, which is 0.00 in whole cents
    "a price of zero": (
        "0.40",
        {
            "action": RuleAction.UNDERCUT_COMPETITOR,
            "action_value": Decimal("99"),
            "max_change_percent": Decimal("100"),
        },
    ),
}


@pytest.mark.parametrize("case", NOTHING_TO_RECOMMEND)
async def test_no_recommendation_without_a_new_price(app, case):
    current, values = NOTHING_TO_RECOMMEND[case]
    product = Product(id=uuid4(), user_id=uuid4(), name="Serum", current_price=Decimal(current))
    rule = a_rule(**values)
    service = object.__new__(app.service.RecommendationService)
    service.settings_service = SimpleNamespace(get_or_create=AsyncMock(return_value=PricingSettings()))
    signals = app.evaluator.MarketSignals(competitor_prices={RIVAL: Decimal("0.40")})

    assert app.simulation._recommended_price(product, rule, signals, {}) == (None, None)
    assert await service._create_rule_based_recommendation(product, product.user_id, rule, {}, signals) is None


@pytest.mark.parametrize(
    ("details", "parts"),
    [
        (
            {
                "rule_type": "volume_surge",
                "mention_count_24h": 30,
                "baseline": 10,
                "surge_ratio": 3.0,
                "threshold_ratio": 2.0,
            },
            ["30 mentions", "usual 10", "2"],
        ),
        ({"rule_type": "viral_detection", "viral_reach": 12000}, ["12,000"]),
        (
            {"rule_type": "time_based", "time_days": "monday,friday", "time_start": "09:00", "time_end": "17:00"},
            ["Monday, Friday", "09:00", "17:00", "UTC"],
        ),
        ({"rule_type": "time_based", "time_days": None, "time_start": None, "time_end": None}, ["every day"]),
    ],
)
def test_the_reason_names_what_the_evaluator_found(app, details, parts):
    reason = app.helpers.ReasoningGenerator._get_rule_type_detail(details["rule_type"], details, a_rule())

    for part in parts:
        assert part in reason


@pytest.mark.parametrize(
    ("values", "percent"),
    [
        ({"action_value": Decimal("29.99")}, "29.99%"),
        ({"action_value": Decimal("29.99"), "competitor_margin_percent": Decimal("8.00")}, "8%"),
        ({**OLD_FORM, "action_value": Decimal("29.99")}, "5%"),
    ],
    ids=["the value", "the margin", "the old form's value"],
)
def test_the_reason_of_an_undercut_names_its_percentage(app, values, percent):
    rule = a_rule(action=RuleAction.UNDERCUT_COMPETITOR, **values)
    details = {"rule_type": "competitor_relative", "competitor_price": 38.0}

    reason = app.helpers.ReasoningGenerator._get_rule_type_detail("competitor_relative", details, rule)

    assert f"{percent} below" in reason
    assert "$38.00" in reason
