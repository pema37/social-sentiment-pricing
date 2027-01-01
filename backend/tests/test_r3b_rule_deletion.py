"""
DELETE /pricing/rules/{id} (2026-12-23): a rule that has made recommendations can be deleted.

price_recommendations.triggered_rule_id and recommendation_outcomes.rule_id are foreign keys to
pricing_rules without ON DELETE. The route deleted the rule only, so PostgreSQL refused the
deletion of every rule that had ever made a recommendation, and the merchant read "A database
error occurred. Please try again later." (503). The recommendations and outcomes stay now,
without the rule.

Deleting a product (2026-12-24): pricing_rules.product_id is such a foreign key too. The deletion
took every rule with the product's id, those that also cover all products, other products or a
category included, and failed when another product's recommendation refers to such a rule. A rule
goes with the product now when it covers nothing else and nothing else refers to it; the others
stay and lose the product_id. The product's id leaves the rules' lists too (2026-12-29), and a rule
goes with the last product of its list: such rules stayed, active and for deleted products only.

The real route and the real ProductService on a real AsyncSession (in-memory SQLite with its
foreign keys switched on), the application modules on the real core.config, as in
tests/test_r3b_apply_b_settings_route.py.
"""

import contextlib
import importlib
import importlib.machinery
import importlib.util
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlalchemy import JSON, event
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

from models.alert import Alert, AlertConfiguration, AlertType
from models.competitor import Competitor
from models.competitor_price_history import CompetitorPriceHistory
from models.competitor_product import CompetitorProduct
from models.integration import Integration, ProductIntegrationLink
from models.price_history import PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.sentiment import Sentiment
from models.social_mention import SocialMention
from models.user import User

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

# The first test pays for importing the models, the database layer and the routes.
pytestmark = pytest.mark.timeout(180)

PRICING_ROUTES = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "pricing"
# Loaded as this package, without api/v1/routes/__init__.py (which imports every router).
ROUTES_PACKAGE = "r3b_rule_deletion_tests_pricing_routes"
TABLES = [
    model.__table__
    for model in (
        User,
        Product,
        PricingRule,
        PriceRecommendation,
        RecommendationOutcome,
        # The other tables a product's deletion empties, and what they refer to.
        AlertConfiguration,
        Alert,
        PriceHistory,
        Sentiment,
        SocialMention,
        Competitor,
        CompetitorProduct,
        CompetitorPriceHistory,
        Integration,
        ProductIntegrationLink,
    )
]


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(ARRAY, "sqlite")
def _array_on_sqlite(type_, compiler, **kw):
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
    """The rules routes and the products' deletion, on freshly imported application modules."""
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
            products=importlib.import_module("services.products.product_service"),
            cascade=importlib.import_module("services.products.cascade_delete"),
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
    engine.dialect.colspecs = {**engine.dialect.colspecs, ARRAY: JSON}

    @event.listens_for(engine.sync_engine, "connect")
    def _foreign_keys_on(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def api(app, session_factory):
    """The rules routes on the test database; set .user_id to sign in."""
    signed_in = SimpleNamespace(user_id=None, client=None)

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


def a_recommendation(
    user_id: UUID,
    product_id: UUID,
    *,
    rule_id: UUID | None = None,
    outcome_rule_id: UUID | None = None,
    number: int = 0,
) -> list:
    """A recommendation for the product and its outcome, in the order they can be stored."""
    now = datetime.now(UTC)
    recommendation = PriceRecommendation(
        id=uuid4(),
        user_id=user_id,
        product_id=product_id,
        triggered_rule_id=rule_id,
        current_price=Decimal("40.00"),
        recommended_price=Decimal("39.20"),
        change_percent=Decimal("-2.00"),
        confidence_score=Decimal("0.90"),
        reasoning=f"The rule triggered ({number})",
        status=RecommendationStatus.APPLIED if number % 2 else RecommendationStatus.PENDING,
        valid_until=now,
        created_at=now,
    )
    outcome = RecommendationOutcome(
        id=uuid4(),
        user_id=user_id,
        product_id=product_id,
        recommendation_id=recommendation.id,
        rule_id=outcome_rule_id,
        rule_type="sentiment_threshold",
        price_before=Decimal("40.00"),
        price_after=Decimal("39.20"),
        price_change_percent=Decimal("-2.00"),
        original_confidence=Decimal("0.90"),
        price_applied_at=now,
        created_at=now,
    )
    return [recommendation, outcome]


async def a_rule(session_factory, user_id: UUID, *, recommendations: int = 0) -> UUID:
    """A rule for all products and, for each of `recommendations`, one it made and its outcome."""
    now = datetime.now(UTC)
    rule = PricingRule(
        id=uuid4(),
        user_id=user_id,
        applies_to_all_products=True,
        name="Cheaper than the rival",
        rule_type=RuleType.SENTIMENT_THRESHOLD,
        action=RuleAction.DECREASE_PERCENT,
        action_value=Decimal("2.00"),
        created_at=now,
    )
    product = Product(id=uuid4(), user_id=user_id, name="Serum", created_at=now, updated_at=now)
    async with session_factory() as db:
        db.add_all([rule, product])
        await db.flush()
        for number in range(recommendations):
            for row in a_recommendation(user_id, product.id, rule_id=rule.id, outcome_rule_id=rule.id, number=number):
                db.add(row)
                await db.flush()
        await db.commit()
    return rule.id


async def rows(session_factory, model, user_id: UUID) -> list:
    async with session_factory() as db:
        return list((await db.execute(select(model).where(model.user_id == user_id))).scalars().all())


async def test_a_rule_that_made_recommendations_can_be_deleted(api, session_factory):
    api.user_id = await a_merchant(session_factory)
    rule_id = await a_rule(session_factory, api.user_id, recommendations=2)

    response = await api.client.delete(f"/api/v1/pricing/rules/{rule_id}")

    assert response.status_code == 204, response.text
    assert await rows(session_factory, PricingRule, api.user_id) == []


async def test_its_recommendations_and_outcomes_stay_without_the_rule(api, session_factory):
    api.user_id = await a_merchant(session_factory)
    rule_id = await a_rule(session_factory, api.user_id, recommendations=2)

    await api.client.delete(f"/api/v1/pricing/rules/{rule_id}")

    recommendations = await rows(session_factory, PriceRecommendation, api.user_id)
    assert [r.triggered_rule_id for r in recommendations] == [None, None]
    assert {r.status for r in recommendations} == {RecommendationStatus.PENDING, RecommendationStatus.APPLIED}
    assert {r.reasoning for r in recommendations} == {"The rule triggered (0)", "The rule triggered (1)"}
    outcomes = await rows(session_factory, RecommendationOutcome, api.user_id)
    # The accuracy of the merchant's rules counts by type: it keeps these.
    assert [(o.rule_id, o.rule_type) for o in outcomes] == [(None, "sentiment_threshold")] * 2


async def test_the_other_rules_keep_theirs(api, session_factory):
    api.user_id = await a_merchant(session_factory)
    deleted = await a_rule(session_factory, api.user_id, recommendations=1)
    kept = await a_rule(session_factory, api.user_id, recommendations=1)

    assert (await api.client.delete(f"/api/v1/pricing/rules/{deleted}")).status_code == 204

    assert [r.id for r in await rows(session_factory, PricingRule, api.user_id)] == [kept]
    recommendations = await rows(session_factory, PriceRecommendation, api.user_id)
    assert sorted(str(r.triggered_rule_id) for r in recommendations) == sorted([str(None), str(kept)])


async def test_another_merchants_rule_is_not_found_and_stays_whole(api, session_factory):
    owner = await a_merchant(session_factory)
    rule_id = await a_rule(session_factory, owner, recommendations=1)
    api.user_id = await a_merchant(session_factory)

    response = await api.client.delete(f"/api/v1/pricing/rules/{rule_id}")

    assert response.status_code == 404
    assert [r.id for r in await rows(session_factory, PricingRule, owner)] == [rule_id]
    assert [r.triggered_rule_id for r in await rows(session_factory, PriceRecommendation, owner)] == [rule_id]


async def test_a_rule_that_never_triggered_is_deleted_as_before(api, session_factory):
    api.user_id = await a_merchant(session_factory)
    rule_id = await a_rule(session_factory, api.user_id)

    assert (await api.client.delete(f"/api/v1/pricing/rules/{rule_id}")).status_code == 204
    assert (await api.client.delete(f"/api/v1/pricing/rules/{rule_id}")).status_code == 404


# ---------------------------------------------------------------------------
# Deleting a product
# ---------------------------------------------------------------------------

# What a rule with the deleted product's id covers besides it.
MORE = {
    "all products": lambda deleted, other: {"applies_to_all_products": True},
    "all products, with an old list": lambda deleted, other: {
        "applies_to_all_products": True,
        "applies_to_products": [deleted],
    },
    "another product": lambda deleted, other: {"applies_to_products": [deleted, other]},
    "a category": lambda deleted, other: {"applies_to_categories": ["Skin care"]},
}
NOTHING_MORE = {
    "its product_id only": lambda deleted, other: {},
    "a list of this product": lambda deleted, other: {"applies_to_products": [deleted]},
    "empty lists": lambda deleted, other: {"applies_to_products": [], "applies_to_categories": []},
}


async def store(session_factory, *new_rows) -> None:
    async with session_factory() as db:
        for row in new_rows:
            db.add(row)
            await db.flush()  # one by one: a row refers to those before it
        await db.commit()


async def two_products(session_factory, user_id: UUID) -> tuple[UUID, UUID]:
    """The product to delete and one that stays."""
    now = datetime.now(UTC)
    deleted, other = [
        Product(id=uuid4(), user_id=user_id, name=name, created_at=now, updated_at=now) for name in ("Serum", "Cream")
    ]
    await store(session_factory, deleted, other)
    return deleted.id, other.id


async def a_rule_of(session_factory, user_id: UUID, product_id: UUID | None, **scope) -> UUID:
    """A stored rule with this product_id."""
    rule = PricingRule(
        id=uuid4(),
        user_id=user_id,
        product_id=product_id,
        name="Cheaper than the rival",
        rule_type=RuleType.COMPETITOR_RELATIVE,
        action=RuleAction.UNDERCUT_COMPETITOR,
        action_value=Decimal("2.00"),
        price_position="above",
        created_at=datetime(2026, 11, 2, tzinfo=UTC),
        updated_at=datetime(2026, 11, 3, tzinfo=UTC),
        **scope,
    )
    await store(session_factory, rule)
    return rule.id


async def delete_product(app, session_factory, user_id: UUID, product_id: UUID) -> bool:
    async with session_factory() as db:
        return await app.products.ProductService(db).delete(product_id, user_id)


async def everything(session_factory, user_id: UUID) -> dict[str, dict]:
    """The merchant's rows, by table and id, with all their columns."""
    found = {}
    for model in (Product, PricingRule, PriceRecommendation, RecommendationOutcome):
        names = [column.name for column in model.__table__.columns]
        found[model.__tablename__] = {
            row.id: {name: getattr(row, name) for name in names} for row in await rows(session_factory, model, user_id)
        }
    return found


@pytest.mark.parametrize("covers", MORE)
async def test_a_rule_that_covers_more_outlives_its_product(app, session_factory, covers):
    owner = await a_merchant(session_factory)
    deleted, other = await two_products(session_factory, owner)
    rule_id = await a_rule_of(session_factory, owner, deleted, **MORE[covers](str(deleted), str(other)))
    before = await everything(session_factory, owner)

    assert await delete_product(app, session_factory, owner, deleted) is True

    after = await everything(session_factory, owner)
    assert list(after["products"]) == [other]
    # Its other values stay, the times of its last save included: what an old rule goes by depends on them.
    stored_before = before["pricing_rules"][rule_id]
    listed = stored_before["applies_to_products"]
    without_it = {"product_id": None, "applies_to_products": listed and [pid for pid in listed if pid != str(deleted)]}
    assert after["pricing_rules"] == {rule_id: {**stored_before, **without_it}}
    [rule] = await rows(session_factory, PricingRule, owner)
    assert rule.applies_to_product(other, "Skin care")


@pytest.mark.parametrize("covers", NOTHING_MORE)
async def test_a_rule_for_one_product_goes_with_it(app, session_factory, covers):
    owner = await a_merchant(session_factory)
    deleted, other = await two_products(session_factory, owner)
    rule_id = await a_rule_of(session_factory, owner, deleted, **NOTHING_MORE[covers](str(deleted), str(other)))
    # What the rule made for the product goes too, so it does not hold the rule back.
    await store(session_factory, *a_recommendation(owner, deleted, rule_id=rule_id, outcome_rule_id=rule_id))

    assert await delete_product(app, session_factory, owner, deleted) is True

    after = await everything(session_factory, owner)
    assert {table: list(ids) for table, ids in after.items()} == {
        "products": [other],
        "pricing_rules": [],
        "price_recommendations": [],
        "recommendation_outcomes": [],
    }


@pytest.mark.parametrize("last", ["the first of the list", "the last of the list"])
@pytest.mark.parametrize("rule_is", ["a list", "a list and a product_id", "switched off"])
async def test_a_rule_goes_with_the_last_product_of_its_list(app, session_factory, rule_is, last):
    """Its products are deleted one after the other. The rule stayed, active, and applied to nothing."""
    owner = await a_merchant(session_factory)
    products = await two_products(session_factory, owner)
    rule_id = await a_rule_of(
        session_factory,
        owner,
        products[0] if rule_is == "a list and a product_id" else None,
        applies_to_products=[str(product_id) for product_id in products],
        is_active=rule_is != "switched off",
    )
    for product_id in products:  # what the rule made for its products goes with them
        await store(session_factory, *a_recommendation(owner, product_id, rule_id=rule_id, outcome_rule_id=rule_id))
    before = (await everything(session_factory, owner))["pricing_rules"][rule_id]
    left, first_deleted = products if last == "the first of the list" else reversed(products)

    assert await delete_product(app, session_factory, owner, first_deleted) is True

    kept = (await everything(session_factory, owner))["pricing_rules"]
    own_id = None if before["product_id"] == first_deleted else before["product_id"]
    assert kept == {rule_id: {**before, "product_id": own_id, "applies_to_products": [str(left)]}}

    assert await delete_product(app, session_factory, owner, left) is True

    assert {table: list(ids) for table, ids in (await everything(session_factory, owner)).items()} == {
        "products": [],
        "pricing_rules": [],
        "price_recommendations": [],
        "recommendation_outcomes": [],
    }


async def test_a_rules_own_product_keeps_it_when_the_last_of_its_list_goes(app, session_factory):
    owner = await a_merchant(session_factory)
    deleted, other = await two_products(session_factory, owner)
    rule_id = await a_rule_of(session_factory, owner, other, applies_to_products=[str(deleted)])

    assert await delete_product(app, session_factory, owner, deleted) is True

    [rule] = await rows(session_factory, PricingRule, owner)
    assert (rule.id, rule.product_id, rule.applies_to_products) == (rule_id, other, [])


async def test_a_product_deleted_earlier_does_not_keep_a_rule(app, session_factory):
    """Until 2026-12-29 its id stayed in the lists. A rule that the deletion does not concern stays as it is."""
    owner = await a_merchant(session_factory)
    deleted, other = [str(product_id) for product_id in await two_products(session_factory, owner)]
    earlier = [str(uuid4()), "not an id"]
    lists = {
        "nothing left": [*earlier, deleted],
        "its id in capitals too": [deleted.upper(), deleted],
        "its product_id and nothing left": earlier,
        "one left": [earlier[0], other, deleted, earlier[1]],
        "not concerned": earlier,
    }
    rules = {
        name: await a_rule_of(
            session_factory, owner, UUID(deleted) if "product_id" in name else None, applies_to_products=listed
        )
        for name, listed in lists.items()
    }

    assert await delete_product(app, session_factory, owner, UUID(deleted)) is True

    left = {rule.id: rule.applies_to_products for rule in await rows(session_factory, PricingRule, owner)}
    assert left == {rules["one left"]: [other], rules["not concerned"]: earlier}


async def test_the_other_rules_stay_as_they_are(app, session_factory):
    """Another merchant's too, even one whose list names the product (an edit could store that until 2026-12-24)."""
    owner, neighbour = await a_merchant(session_factory), await a_merchant(session_factory)
    deleted, other = await two_products(session_factory, owner)
    for user_id, listed in ((owner, [str(other)]), (neighbour, [str(deleted)])):
        await a_rule_of(session_factory, user_id, None, applies_to_products=listed)
        await a_rule_of(session_factory, user_id, None, applies_to_categories=["Skin care"])
    await a_rule_of(session_factory, owner, other)
    before = [(await everything(session_factory, user_id))["pricing_rules"] for user_id in (owner, neighbour)]

    assert await delete_product(app, session_factory, owner, deleted) is True

    after = [(await everything(session_factory, user_id))["pricing_rules"] for user_id in (owner, neighbour)]
    assert after == before


async def test_a_rule_of_another_account_does_not_hold_the_product(app, session_factory):
    """No route stores one with this product_id, but the foreign key does not ask whose the rule is."""
    owner, neighbour = await a_merchant(session_factory), await a_merchant(session_factory)
    deleted, _ = await two_products(session_factory, owner)
    await a_rule_of(session_factory, neighbour, deleted)
    wider = await a_rule_of(session_factory, neighbour, deleted, applies_to_categories=["Skin care"])

    assert await delete_product(app, session_factory, owner, deleted) is True

    [left] = await rows(session_factory, PricingRule, neighbour)
    assert (left.id, left.product_id, left.applies_to_categories) == (wider, None, ["Skin care"])


@pytest.mark.parametrize("named_by", ["its product_id", "its list"])
@pytest.mark.parametrize("refers", ["rule_id", "outcome_rule_id"])
async def test_a_rule_another_products_recommendation_refers_to_stays(app, session_factory, refers, named_by):
    """Made before the merchant narrowed the rule to one product. The product could not be deleted."""
    owner = await a_merchant(session_factory)
    deleted, other = await two_products(session_factory, owner)
    if named_by == "its list":
        rule_id = await a_rule_of(session_factory, owner, None, applies_to_products=[str(deleted)])
        without_it = {"applies_to_products": []}
    else:
        rule_id = await a_rule_of(session_factory, owner, deleted)
        without_it = {"product_id": None}
    await store(session_factory, *a_recommendation(owner, other, **{refers: rule_id}))
    before = await everything(session_factory, owner)

    assert await delete_product(app, session_factory, owner, deleted) is True

    after = await everything(session_factory, owner)
    assert list(after["products"]) == [other]
    assert after["pricing_rules"] == {rule_id: {**before["pricing_rules"][rule_id], **without_it}}
    for table in ("price_recommendations", "recommendation_outcomes"):
        assert after[table] == before[table]


async def test_the_preview_counts_what_the_deletion_deletes(app, session_factory):
    owner = await a_merchant(session_factory)
    deleted, other = await two_products(session_factory, owner)
    alone = await a_rule_of(session_factory, owner, deleted)
    everywhere = await a_rule_of(session_factory, owner, deleted, applies_to_all_products=True)
    named_elsewhere = await a_rule_of(session_factory, owner, deleted)
    of_the_other = await a_rule_of(session_factory, owner, other)
    await a_rule_of(session_factory, owner, None, applies_to_products=[str(deleted)])
    of_both = await a_rule_of(session_factory, owner, None, applies_to_products=[str(deleted), str(other)])
    await store(session_factory, *a_recommendation(owner, deleted, rule_id=alone, outcome_rule_id=alone))
    await store(session_factory, *a_recommendation(owner, other, rule_id=named_elsewhere))
    before = await everything(session_factory, owner)

    async with session_factory() as db:
        preview = await app.cascade.get_deletion_preview(db, deleted)
        await db.commit()
    assert await everything(session_factory, owner) == before

    async with session_factory() as db:
        counts = await app.cascade.cascade_delete_product(db, deleted)
        await db.commit()
    assert preview["related_records"] == counts
    assert {table: number for table, number in counts.items() if number} == {
        "recommendation_outcomes": 1,
        "price_recommendations": 1,
        "pricing_rules": 2,
    }
    assert preview["total_records"] == 4
    left = await rows(session_factory, PricingRule, owner)
    assert {rule.id: (rule.product_id, rule.applies_to_products) for rule in left} == {
        everywhere: (None, None),
        named_elsewhere: (None, None),
        of_the_other: (other, None),
        of_both: (None, [str(other)]),
    }


async def test_the_rules_are_locked_before_their_lists_are_changed(app, session_factory):
    """
    What PostgreSQL is asked, since SQLite has no row locks: two products deleted at once, or an edit
    of the rule meanwhile, would each write a list without the other's change. Only the rules that
    name the product are locked, in a fixed order and as an edit locks them (a recommendation could
    name one that is being deleted), and a preview locks none.
    """
    owner = await a_merchant(session_factory)
    deleted, other = await two_products(session_factory, owner)
    both = [str(deleted), str(other)]
    named = [await a_rule_of(session_factory, owner, None, applies_to_products=both) for _ in range(2)]
    await a_rule_of(session_factory, owner, other)
    engine, asked = session_factory.kw["bind"].sync_engine, []

    def executed(_connection, statement, *_):
        compiled = statement.compile(dialect=postgresql.dialect())
        asked.append((" ".join(str(compiled).split()), compiled.params))

    event.listen(engine, "before_execute", executed)
    try:
        async with session_factory() as db:
            await app.cascade.get_deletion_preview(db, deleted)
        assert not [sql for sql, _ in asked if " FOR " in sql]
        asked.clear()
        assert await delete_product(app, session_factory, owner, deleted) is True
    finally:
        event.remove(engine, "before_execute", executed)

    locks = [number for number, (sql, _) in enumerate(asked) if "FROM pricing_rules" in sql and " FOR " in sql]
    for sql, parameters in (asked[lock] for lock in locks):  # to hold them before the product, and to read their lists
        assert sql.endswith("ORDER BY pricing_rules.id FOR UPDATE")
        [locked] = parameters.values()
        assert sorted(locked) == sorted(named)
    held = [number for number, (sql, _) in enumerate(asked) if sql.startswith("SELECT products.id FROM products")]
    [product] = [number for number in held if asked[number][0].endswith("FOR UPDATE")]
    writes = [number for number, (sql, _) in enumerate(asked) if sql.startswith("UPDATE pricing_rules")]
    assert len(locks) == len(writes) == 2
    assert locks[0] < product < locks[1] < min(writes)


# ---------------------------------------------------------------------------
# The alerts for a deleted product (2026-12-30)
# ---------------------------------------------------------------------------


async def an_alert_for(session_factory, user_id: UUID, product_ids: list[str] | None) -> UUID:
    config = AlertConfiguration(
        id=uuid4(), user_id=user_id, name="Moves", alert_type=AlertType.PRICE_APPLIED, product_ids=product_ids
    )
    await store(session_factory, config)
    return config.id


async def alerts_for(session_factory, user_id: UUID) -> dict[UUID, tuple]:
    configs = await rows(session_factory, AlertConfiguration, user_id)
    return {config.id: (config.product_ids, config.is_active) for config in configs}


async def test_a_deleted_product_leaves_the_alerts(app, session_factory):
    """
    It stayed in their lists: the settings page counted it as a chosen product, and an alert for it alone
    looked switched on and could never come.
    """
    owner, neighbour = await a_merchant(session_factory), await a_merchant(session_factory)
    deleted, other = [str(product_id) for product_id in await two_products(session_factory, owner)]
    earlier = str(uuid4())  # deleted while the lists were not looked at
    lists = {
        "both": [deleted, other],
        "it alone": [deleted],
        "it in two spellings": [deleted, deleted.upper()],
        "it and one deleted earlier": [earlier, deleted],
        "the other": [other],
        "every product": None,
        "not concerned": [earlier],
    }
    alerts = {name: await an_alert_for(session_factory, owner, listed) for name, listed in lists.items()}
    theirs = await an_alert_for(session_factory, neighbour, [deleted])

    assert await delete_product(app, session_factory, owner, UUID(deleted)) is True

    assert await alerts_for(session_factory, owner) == {
        alerts["both"]: ([other], True),
        alerts["it alone"]: ([], False),
        alerts["it in two spellings"]: ([], False),
        alerts["it and one deleted earlier"]: ([], False),
        alerts["the other"]: ([other], True),
        alerts["every product"]: (None, True),
        alerts["not concerned"]: ([earlier], True),
    }
    assert await alerts_for(session_factory, neighbour) == {theirs: ([deleted], True)}


async def test_the_alerts_are_locked_before_the_recommendations_and_not_for_a_preview(app, session_factory):
    """
    An alert that is made writes its configuration, then refers to the product and the recommendation: a
    deletion that took those first could wait for the alert while the alert waits for it. (The product is
    held before, in a way that lets others refer to it: FOR NO KEY UPDATE.)
    """
    owner = await a_merchant(session_factory)
    deleted, other = await two_products(session_factory, owner)
    alert = await an_alert_for(session_factory, owner, [str(deleted), str(other)])
    engine, asked = session_factory.kw["bind"].sync_engine, []

    def executed(_connection, statement, *_):
        asked.append(" ".join(str(statement.compile(dialect=postgresql.dialect())).split()))

    event.listen(engine, "before_execute", executed)
    try:
        async with session_factory() as db:
            await app.cascade.get_deletion_preview(db, deleted)
        assert not [sql for sql in asked if "alert_configurations" in sql]
        asked.clear()
        assert await delete_product(app, session_factory, owner, deleted) is True
    finally:
        event.remove(engine, "before_execute", executed)

    product, alerts, for_good, recommendations, *_ = [sql for sql in asked if " FOR " in sql]
    assert "FROM products" in product and product.endswith("FOR NO KEY UPDATE")
    assert "FROM alert_configurations" in alerts and alerts.endswith("ORDER BY alert_configurations.id FOR UPDATE")
    assert "FROM products" in for_good and for_good.endswith("ORDER BY products.id FOR UPDATE")
    assert "FROM price_recommendations" in recommendations
    assert await alerts_for(session_factory, owner) == {alert: ([str(other)], True)}
