"""
A list that is read page after page has one order (BUG-658, 2026-12-23).

The competitors and their products came in none, and pricing rules made in one moment in any, as did
the alerts of one run (2026-12-30).
PostgreSQL may then put a row on two pages and another one on none, and what loads all pages would
show the first twice and miss the second.
"""

import importlib
import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import JSON
from sqlalchemy.dialects.postgresql import ARRAY
from sqlmodel import SQLModel

pytestmark = pytest.mark.timeout(300)

ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes"
MERCHANT, PRODUCT, COMPETITOR = uuid4(), uuid4(), uuid4()
MONDAY = datetime(2026, 12, 21, tzinfo=UTC)
# As they are stored: two of one moment, the higher id first, then a newer one.
STORED = [(UUID(int=2), MONDAY), (UUID(int=1), MONDAY), (UUID(int=3), MONDAY + timedelta(days=1))]
NEWEST_FIRST = [str(UUID(int=number)) for number in (3, 1, 2)]


@pytest.fixture(scope="module")
def load(real_application_modules):
    """load("competitors/crud"): the routes of that file, without the package that imports every router."""

    def routes_of(file: str):
        name = f"list_orders_{file.replace('/', '_')}_routes"
        spec = importlib.util.spec_from_file_location(name, ROUTES / f"{file}.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module  # pydantic looks up the module of PaginatedResponse[...]
        try:
            spec.loader.exec_module(module)
        finally:
            del sys.modules[name]
        return module

    return routes_of


@pytest_asyncio.fixture
async def models(sqlite, tables):
    alert = importlib.import_module("models.alert")
    found = SimpleNamespace(
        AlertConfiguration=alert.AlertConfiguration,
        Alert=alert.Alert,
        Competitor=importlib.import_module("models.competitor").Competitor,
        CompetitorProduct=importlib.import_module("models.competitor_product").CompetitorProduct,
        PricingRule=importlib.import_module("models.pricing_rule").PricingRule,
    )
    sqlite.engine.dialect.colspecs = {**sqlite.engine.dialect.colspecs, ARRAY: JSON}
    async with sqlite.engine.begin() as connection:
        more = [model.__table__ for model in vars(found).values()]
        await connection.run_sync(SQLModel.metadata.create_all, tables=more)
    return SimpleNamespace(**vars(found), Product=tables.Product)


def competitor(models, **values):
    return models.Competitor(user_id=MERCHANT, name="Shop", **values)


def competitor_product(models, **values):
    return models.CompetitorProduct(
        product_id=PRODUCT,
        competitor_id=COMPETITOR,
        competitor_product_name="Mug",
        competitor_product_url="https://shop.example/mug",
        **values,
    )


def pricing_rule(models, **values):
    return models.PricingRule(
        user_id=MERCHANT,
        name="Rule",
        rule_type="competitor_relative",
        action="decrease_percent",
        action_value=5,
        **values,
    )


def alert(models, **values):
    return models.Alert(
        user_id=MERCHANT,
        alert_type="price_applied",
        title="A price changed",
        message="Mug: $10.00 to $11.00",
        channels_sent=[],
        channels_failed=[],
        **values,
    )


@pytest.mark.parametrize(
    ("file", "path", "row"),
    [
        ("alerts/management", "/", alert),
        ("competitors/crud", "/", competitor),
        ("competitors/products", "/products/", competitor_product),
        ("pricing/rules", "/rules", pricing_rule),
    ],
)
async def test_the_pages_of_a_list_have_one_order(make_app, load, session_factory, models, file, path, row):
    async with session_factory() as session:
        session.add(models.Product(id=PRODUCT, user_id=MERCHANT, name="Mug", base_price=10, current_price=10))
        session.add(models.Competitor(id=COMPETITOR, user_id=uuid4(), name="Shop"))
        await session.commit()
        for row_id, created_at in STORED:
            session.add(row(models, id=row_id, created_at=created_at))
            await session.commit()
    client = make_app(load(file), session=session_factory, user=SimpleNamespace(id=MERCHANT))

    pages = [
        (await client.get(f"/api/v1/integrations{path}", params={"page": page, "page_size": 1})).json()["items"]
        for page in (1, 2, 3)
    ]

    assert [item["id"] for page in pages for item in page] == NEWEST_FIRST
