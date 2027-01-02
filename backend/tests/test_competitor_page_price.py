"""
BUG-836: the price history of a competitor's product holds what its page showed, and nothing else.

The stored price of a listing has three writers: a read of the page (POST /competitors/products/{id}/scrape),
PATCH /competitors/products/{id} and a bulk search that links what it finds. Until 2026-12-31 an entry of the
history was measured against the stored price. A page that had 30.00 all the time, with 45.00 entered between
two reads, got the entry "45.00 to 30.00": GET /competitors/alerts listed it, and an alert on competitor prices
told the merchant about a price drop that no page had shown. An entry is now measured against the one before it.

The same price is what a new one has to be plausible against, beside the stored one: a misread price that the
merchant has corrected, or a wrong price they typed in, must not keep the page from being read for ever.

The real routes, on an AsyncSession over SQLite in memory. Replaced: who is signed in, and the page itself.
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
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from slowapi.errors import RateLimitExceeded
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

from models.competitor import Competitor
from models.competitor_price_history import CompetitorPriceHistory
from models.competitor_product import CompetitorProduct
from models.integration import Integration, ProductIntegrationLink
from models.product import Product
from models.user import User

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

# The first test pays for importing the models, the database layer and the services.
pytestmark = pytest.mark.timeout(300)

ROUTES = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes"
# Loaded as this package, without api/v1/routes/__init__.py (which imports every router).
ROUTES_PACKAGE = "competitor_page_price_tests_routes"
API = "/api/v1/competitors"
TABLES = [
    model.__table__
    for model in (
        User,
        Product,
        Integration,
        ProductIntegrationLink,
        Competitor,
        CompetitorProduct,
        CompetitorPriceHistory,
    )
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


# Everything first-party except models.*: a SQLModel table can be defined only once per process.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module")
def app():
    """The competitors' routes and the alerts' task on freshly imported modules; the copies loaded before go back."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    spec = importlib.machinery.ModuleSpec(ROUTES_PACKAGE, None, is_package=True)
    spec.submodule_search_locations = [str(ROUTES)]
    sys.modules[ROUTES_PACKAGE] = importlib.util.module_from_spec(spec)
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost: not here.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            rate_limit = importlib.import_module("core.rate_limit")
        yield SimpleNamespace(
            rate_limit=rate_limit,
            get_current_user=importlib.import_module("core.deps").get_current_user,
            get_session=importlib.import_module("db.session").get_session,
            competitors=importlib.import_module(f"{ROUTES_PACKAGE}.competitors"),
            scraper=importlib.import_module("services.competitor_scraper"),
            alert_tasks=importlib.import_module("workers.tasks.alert_tasks"),
            alert_rules=importlib.import_module("services.notification.alert_rules"),
        )
    finally:
        for name in [n for n in sys.modules if n == ROUTES_PACKAGE or n.startswith(ROUTES_PACKAGE + ".")]:
            del sys.modules[name]
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def listing(app, sessions, monkeypatch):
    """
    A merchant's product with one listing of a competitor, linked by hand: no price yet.

    .read(price, currency=None, is_available=True) reads the page, which shows that, and returns the route's
    answer; .refuses(...) does the same and returns the error; .enter(**fields) is the PATCH; .stored() the
    listing; .history() its entries, oldest first, as (old price, new price, kind); .alerts() what GET /alerts
    lists; .events() what an alert on competitor prices reports, from a change of 5% on.
    """
    owner = User(id=uuid4(), email="owner@example.com", hashed_password="x", is_active=True)
    product = Product(id=uuid4(), user_id=owner.id, name="Serum", current_price=Decimal("40.00"))
    rival = Competitor(id=uuid4(), user_id=owner.id, name="Rival")
    async with sessions() as db:
        for row in (owner, product, rival):
            db.add(row)
            await db.flush()
        await db.commit()

    async def request_session():
        async with sessions() as session:
            yield session

    application = FastAPI()
    application.state.limiter = app.rate_limit.limiter
    application.add_exception_handler(RateLimitExceeded, app.rate_limit.rate_limit_exceeded_handler)
    application.include_router(app.competitors.router, prefix="/api/v1")
    application.dependency_overrides[app.get_session] = request_session
    application.dependency_overrides[app.get_current_user] = lambda: owner
    app.rate_limit.limiter.reset()
    shown = {}

    async def fetch(url, _config, _country):
        return url

    async def read_page(page, config):
        return shown["price"], str(shown["price"]), shown["is_available"], shown["currency"]

    monkeypatch.setattr(app.scraper.competitor_scraper, "_fetch_page", fetch)
    monkeypatch.setattr(app.scraper.competitor_scraper, "_read_page", read_page)

    async def ask(method, path, refused=False, **request):
        response = await client.request(method, f"{API}{path}", **request)
        assert (response.status_code == 502) if refused else (response.status_code < 300), response.text
        return response.json()

    transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.actualprice.test") as client:
        body = {
            "product_id": str(product.id),
            "competitor_id": str(rival.id),
            "competitor_product_name": "Rival serum",
            "competitor_product_url": "https://rival.example/serum",
        }
        path = f"/products/{(await ask('POST', '/products/', json=body))['id']}"

        async def read(price, currency=None, is_available=True, refused=False):
            shown.update(price=Decimal(price), currency=currency, is_available=is_available)
            return await ask("POST", f"{path}/scrape", refused)

        async def refuses(price, **more):
            return (await read(price, refused=True, **more))["detail"]

        async def rows(model):
            async with sessions() as db:
                return list((await db.execute(select(model))).scalars())

        async def history():
            entries = sorted(await rows(CompetitorPriceHistory), key=lambda entry: entry.observed_at)
            return [
                (entry.old_price and str(entry.old_price), str(entry.new_price), entry.change_type) for entry in entries
            ]

        async def stored():
            (row,) = await rows(CompetitorProduct)
            return row

        async def events():
            now = datetime.now(UTC)
            async with sessions() as db:
                found = await app.alert_tasks._competitor_price_changes(
                    db, owner.id, now - timedelta(hours=1), now, app.alert_rules.Thresholds(5), None, frozenset()
                )
            return [(event.old_value, event.new_value) for event in found]

        yield SimpleNamespace(
            read=read,
            refuses=refuses,
            enter=lambda **fields: ask("PATCH", path, json=fields),
            stored=stored,
            history=history,
            alerts=lambda: ask("GET", "/alerts"),
            events=events,
        )
    app.rate_limit.limiter.reset()


async def test_a_page_that_kept_its_price_made_no_change(listing):
    await listing.read("30.00")
    await listing.enter(current_price="45.00")

    answer = await listing.read("30.00")

    assert (answer["change_type"], answer["old_price"], answer["new_price"]) == ("no_change", "30.00", "30.00")
    assert await listing.history() == [(None, "30.00", "initial")]
    assert await listing.alerts() == [] and await listing.events() == []
    assert (await listing.stored()).current_price == Decimal("30.00")  # what the page shows, not what was entered


async def test_a_change_of_the_page_is_measured_against_what_it_showed(listing):
    await listing.read("30.00")
    await listing.enter(current_price="45.00")

    answer = await listing.read("24.00")

    assert (answer["old_price"], answer["change_percent"]) == ("30.00", "-20.00")
    assert await listing.history() == [(None, "30.00", "initial"), ("30.00", "24.00", "promotion")]
    assert [(alert["old_price"], alert["new_price"]) for alert in await listing.alerts()] == [("30.00", "24.00")]
    assert await listing.events() == [(30.0, 24.0)]


async def test_a_change_that_was_entered_before_the_page_was_read_is_one(listing):
    """The page went to 45.00, the merchant saw it first. It was no change: the history kept 30.00."""
    await listing.read("30.00")
    await listing.enter(current_price="45.00")

    await listing.read("45.00")

    assert await listing.history() == [(None, "30.00", "initial"), ("30.00", "45.00", "increase")]
    assert await listing.events() == [(30.0, 45.0)]


async def test_back_in_stock_at_the_price_it_had(listing):
    await listing.read("30.00")
    await listing.read("30.00", is_available=False)
    await listing.enter(current_price="45.00")

    await listing.read("30.00", is_available=True)

    assert await listing.history() == [(None, "30.00", "initial"), ("30.00", "30.00", "restock")]
    assert [alert["alert_type"] for alert in await listing.alerts()] == ["back_in_stock"]
    assert await listing.events() == []


async def test_the_first_price_of_another_page_is_no_change(listing):
    await listing.read("30.00")
    await listing.enter(competitor_product_url="https://rival.example/serum-large")

    await listing.read("45.00")
    await listing.read("40.00")

    assert await listing.history() == [
        (None, "30.00", "initial"),
        (None, "45.00", "initial"),
        ("45.00", "40.00", "promotion"),
    ]
    assert await listing.events() == [(45.0, 40.0)]


async def test_a_price_entered_with_another_currency_is_not_what_the_page_showed(listing):
    await listing.read("30.00", currency="USD")
    await listing.enter(current_price="27.00", currency="EUR")

    await listing.read("30.00", currency="USD")

    assert await listing.history() == [(None, "30.00", "initial")]
    stored = await listing.stored()
    assert (stored.current_price, stored.currency) == (Decimal("30.00"), "USD")


async def test_a_misread_price_that_the_merchant_corrected_begins_no_change(listing):
    """A change of 10,900 % did not fit its column either: the page could not be read any more."""
    await listing.read("2.00")
    await listing.enter(current_price="220.00")

    await listing.read("220.00")
    await listing.read("200.00")

    assert await listing.history() == [
        (None, "2.00", "initial"),
        (None, "220.00", "initial"),
        ("220.00", "200.00", "decrease"),
    ]
    assert await listing.events() == [(220.0, 200.0)]


@pytest.mark.parametrize(("price", "named"), [("0.99", "$0.99"), ("2095.00", "$2,095.00")])
async def test_a_first_price_far_from_the_products_own_is_refused_until_it_is_typed_in(listing, price, named):
    """The product costs 40.00 here. "From 0.99 a month" was its competitor's price (BUG-1172)."""
    assert f"Price {named} is too far from your price of $40.00" in await listing.refuses(price)
    assert (await listing.stored()).current_price is None and await listing.history() == []

    await listing.enter(current_price=price)
    await listing.read(price)

    assert await listing.history() == [(None, price, "initial")]


async def test_a_price_no_page_has_shown_gives_way_to_a_pages_near_ours(listing):
    """A search took "$5.99 shipping" for the price: the page's own was 6.5 times that, and refused every day."""
    await listing.enter(current_price="5.99")
    assert "50.1x the last price $5.99" in await listing.refuses("300.00")

    await listing.read("39.00")

    assert await listing.history() == [(None, "39.00", "initial")]
    assert (await listing.stored()).current_price == Decimal("39.00")


async def test_a_price_the_page_has_shown_is_the_measure_even_for_one_near_ours(listing):
    await listing.read("5.00")
    assert "9.0x the last price $5.00" in await listing.refuses("45.00")

    await listing.enter(current_price="5.50")  # typed in: the page has shown 5.00 all the same
    assert "x the last price" in await listing.refuses("45.00")


@pytest.mark.parametrize("typed", ["2.00", "3000.00"])
async def test_a_wrong_price_that_was_typed_in_gives_way_to_the_pages(listing, typed):
    await listing.read("30.00")
    await listing.enter(current_price=typed)

    answer = await listing.read("30.00")

    assert answer["change_type"] == "no_change"
    assert (await listing.stored()).current_price == Decimal("30.00")


async def test_the_refusal_names_the_currency(listing):
    """BUG-687: a merchant reads it, and euros had a "$"."""
    await listing.read("30.00", currency="EUR")
    assert "Price 3,000.00 EUR is 100.0x the last price 30.00 EUR." in await listing.refuses("3000.00", currency="EUR")


async def test_a_price_far_from_all_that_is_known_is_refused(listing):
    await listing.read("30.00", currency="USD")
    assert "100.0x the last price $30.00" in await listing.refuses("3000.00", currency="USD")

    await listing.enter(current_price="27.00", currency="EUR")  # no measure for a price in USD
    assert "100.0x the last price $30.00" in await listing.refuses("3000.00", currency="USD")

    assert await listing.history() == [(None, "30.00", "initial")]


async def test_a_page_read_before_it_had_a_history(listing, sessions):
    """Its first price made no entry when the same price had been entered (before BUG-1040): the stored one counts."""
    await listing.enter(current_price="30.00")
    async with sessions() as db:
        (row,) = (await db.execute(select(CompetitorProduct))).scalars()
        row.last_price_update = datetime.now(UTC) - timedelta(days=5)
        await db.commit()

    await listing.read("24.00")

    assert await listing.history() == [("30.00", "24.00", "promotion")]


async def test_the_entries_of_another_listing_do_not_count(listing, sessions):
    await listing.read("30.00")
    async with sessions() as db:
        first = (await listing.stored()).model_dump(exclude={"id"})
        other = CompetitorProduct(**{**first, "product_id": first["product_id"], "competitor_product_name": "Another"})
        db.add(other)
        await db.flush()
        db.add(
            CompetitorPriceHistory(
                competitor_product_id=other.id,
                new_price=Decimal("99.00"),
                scraped_url=other.competitor_product_url,
                observed_at=datetime.now(UTC) + timedelta(minutes=1),
            )
        )
        await db.commit()

    answer = await listing.read("30.00")

    assert answer["change_type"] == "no_change"
