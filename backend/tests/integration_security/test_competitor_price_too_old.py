"""
A competitor's price that was not read again for a week is left out of recommendations (BUG-1146).

They used a price however old it was. A price typed in for a listing without an address stays: there is no page to
read it on again. The services, the routes and the database (SQLite) are real; the merchant, the routes and the
helpers are those of test_store_currency.py, whose prices in another currency are left out in the same places.
"""
# ruff: noqa: F811

import importlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from tests.integration_security.test_store_currency import (  # noqa: F401  fixtures and helpers
    analysis,
    compared,
    competitor_products,
    generation,
    matching,
    merchant,
    modules,
    sqlite,
    tracked,
)

pytestmark = pytest.mark.timeout(300)

DAY, MINUTE = timedelta(days=1), timedelta(minutes=1)
PAGE = "https://shop.example/mug"


@pytest.fixture
def priced(merchant):
    """
    priced(product, price, age, address=PAGE, name=None, **fields) links a listing of a competitor (by default of one
    for this price) whose price was read or typed that long ago.
    """

    async def add(product_id, price, age, address=PAGE, name=None, **fields):
        shop = importlib.import_module("models.competitor").Competitor(
            user_id=merchant.id, name=name or f"Shop {price}", website="https://shop.example"
        )
        listing = importlib.import_module("models.competitor_product").CompetitorProduct(
            product_id=product_id,
            competitor_id=shop.id,
            competitor_product_name="Mug",
            competitor_product_url=address,
            current_price=price and Decimal(price),
            updated_at=datetime.now(UTC) - age,
            **fields,
        )
        async with merchant.sessions() as session:
            session.add(shop)
            await session.flush()
            session.add(listing)
            await session.commit()
        return listing

    return add


@pytest.mark.parametrize(
    ("age", "address", "price", "too_old"),
    [
        (7 * DAY - MINUTE, PAGE, "8.00", False),
        (7 * DAY + MINUTE, PAGE, "8.00", True),
        (400 * DAY, "", "8.00", False),
        (400 * DAY, PAGE, None, False),  # there is no price that could be
    ],
)
async def test_how_old_a_price_can_be(merchant, priced, age, address, price, too_old):
    listing = await priced(await merchant.product(), price, age, address)

    assert listing.price_too_old is too_old
    listing.updated_at = listing.updated_at.replace(tzinfo=None)  # as SQLite and an old driver give it
    assert listing.price_too_old is too_old


@pytest.fixture
async def mug(merchant, priced):
    """A product with a price read yesterday, one that nobody has read again for eight days, and a typed one."""
    product = await merchant.product()  # its price is 10
    await priced(product, "8.00", DAY)
    await priced(product, "20.00", 8 * DAY)
    await priced(product, "30.00", 8 * DAY, address="")
    return product


async def test_a_recommendation_does_not_read_it(merchant, mug):
    async with merchant.sessions() as session:
        signals = importlib.import_module("services.pricing.signal_processor").SignalProcessor(session)
        prices = await signals._get_competitor_prices(mug)

    assert list(prices.values()) == [Decimal("8.00"), Decimal("30.00")]


async def test_a_products_price_suggestion_does_not_read_it(merchant, mug):
    async with merchant.sessions() as session:
        service = importlib.import_module("services.products.product_service").ProductService(session)
        prices = await service._fetch_competitor_prices(mug)

    assert sorted(found.competitor_price for found in prices) == [Decimal("8.00"), Decimal("30.00")]


@pytest.mark.parametrize(("age", "queued"), [(DAY, True), (8 * DAY, False)])
async def test_the_half_hourly_check_asks_for_no_recommendation_because_of_it(
    merchant, priced, tables, monkeypatch, age, queued
):
    task = importlib.import_module("workers.tasks.pricing_tasks")
    asked_for = []
    monkeypatch.setattr(task, "get_task_session_maker", lambda: merchant.sessions)
    monkeypatch.setattr(
        task, "generate_recommendation_for_product", SimpleNamespace(delay=lambda *ids: asked_for.append(ids))
    )
    await merchant._add(tables.User(id=merchant.id, email="m@shop.example", username="m", hashed_password="x"))
    product = await merchant.product()
    await priced(product, "20.00", age)

    await task._check_competitor_prices()

    assert asked_for == ([(str(product), str(merchant.id))] if queued else [])


async def test_the_comparison_leaves_it_out_and_says_so(make_app, analysis, merchant, mug, priced):
    prices, position, text = await compared(make_app, analysis, merchant, mug)

    assert (prices, position) == ([8, 30], "middle")
    assert text == (
        "Competitively positioned. Monitor for competitor changes. "
        "1 of 3 competitor prices left out: they were not read again for more than 7 days."
    )

    in_cad = await merchant.product(await merchant.store("CAD"))
    await priced(in_cad, "8.00", 8 * DAY, currency="CAD")
    await priced(in_cad, "9.00", 8 * DAY, currency="EUR")
    assert await compared(make_app, analysis, merchant, in_cad) == (
        [],
        "no_data",
        "1 of 2 competitor prices left out: they are in another currency than your store (EUR). "
        "1 of 2 competitor prices left out: they were not read again for more than 7 days.",
    )


async def test_the_diagnosis_names_it(make_app, generation, merchant, mug):
    client = make_app(generation, session=merchant.sessions, user=SimpleNamespace(id=merchant.id))

    answer = await client.get(f"/api/v1/integrations/recommendations/diagnose/{mug}")

    issues = [issue for issue in answer.json()["issues"] if issue.startswith("COMPETITOR_PRICE")]
    assert issues == [
        "COMPETITOR_PRICE_TOO_OLD: The price of competitor 'Shop 20.00' was not read again for more than 7 days, so "
        "it is not used"
    ]


async def test_the_diagnosis_and_the_engine_agree_on_a_sold_out_page_beside_an_old_price(
    make_app, generation, merchant, priced
):
    """A sold-out page counts when the competitor has no available one with a price: one too old is none."""
    product = await merchant.product()
    await priced(product, "20.00", 8 * DAY, name="Rival")
    await priced(product, "30.00", DAY, name="Rival", price_available=False)
    client = make_app(generation, session=merchant.sessions, user=SimpleNamespace(id=merchant.id))

    answer = await client.get(f"/api/v1/integrations/recommendations/diagnose/{product}")
    async with merchant.sessions() as session:
        signals = importlib.import_module("services.pricing.signal_processor").SignalProcessor(session)
        prices = await signals._get_competitor_prices(product)

    assert list(prices.values()) == [Decimal("30.00")]
    issues = [issue.partition(":")[0] for issue in answer.json()["issues"] if issue.startswith("COMPETITOR_")]
    assert issues == ["COMPETITOR_PRICE_TOO_OLD"]


async def test_the_listing_says_so_and_what_the_last_look_met(make_app, competitor_products, merchant, mug, priced):
    looked_at = datetime(2026, 12, 30, 12, tzinfo=UTC)
    listing = await priced(mug, "21.00", 9 * DAY, last_checked_at=looked_at, last_check_error="HTTP 403")
    client = make_app(competitor_products, session=merchant.sessions, user=SimpleNamespace(id=merchant.id))

    listed = (await client.get("/api/v1/integrations/products/")).json()["items"]
    details = (await client.get(f"/api/v1/integrations/products/{listing.id}")).json()

    assert {item["current_price"]: item["price_too_old"] for item in listed} == {
        "8.00": False,
        "20.00": True,
        "30.00": False,
        "21.00": True,
    }
    [item] = [item for item in listed if item["id"] == str(listing.id)]
    for answer in (item, details):
        assert (answer["price_too_old"], answer["last_check_error"]) == (True, "HTTP 403")
        assert datetime.fromisoformat(answer["last_checked_at"]) == looked_at


async def test_a_search_that_finds_the_same_price_again_makes_it_one_of_today(merchant, tracked):
    product = await merchant.product()
    listing = await tracked(product, "Mug $8.99")
    async with merchant.sessions() as session:
        (await session.get(type(listing), listing.id)).updated_at = datetime.now(UTC) - 8 * DAY
        await session.commit()

    assert (await tracked(product, "Mug $8.99")).price_too_old is False


async def test_a_price_typed_in_is_one_of_today(make_app, competitor_products, merchant, priced):
    read = datetime.now(UTC) - 9 * DAY
    listing = await priced(await merchant.product(), "20.00", 9 * DAY, last_price_update=read)
    client = make_app(competitor_products, session=merchant.sessions, user=SimpleNamespace(id=merchant.id))

    answer = await client.patch(f"/api/v1/integrations/products/{listing.id}", json={"current_price": "20.00"})

    said = answer.json()
    assert (said["current_price"], said["price_too_old"], said["last_price_update"]) == ("20.00", False, None)


async def test_another_address_ends_what_was_noted_of_the_old_page(make_app, competitor_products, merchant, priced):
    listing = await priced(await merchant.product(), "21.00", 9 * DAY)
    client = make_app(competitor_products, session=merchant.sessions, user=SimpleNamespace(id=merchant.id))

    async def after(**change):
        async with merchant.sessions() as session:
            row = await session.get(type(listing), listing.id)
            row.last_checked_at, row.check_failures, row.last_check_error = datetime.now(UTC), 6, "HTTP 404"
            await session.commit()
        answer = await client.patch(f"/api/v1/integrations/products/{listing.id}", json=change)
        assert answer.status_code == 200, answer.text
        async with merchant.sessions() as session:
            row = await session.get(type(listing), listing.id)
            return row.last_checked_at is None, row.check_failures, row.last_check_error

    assert await after(notes="the blue one") == (False, 6, "HTTP 404")
    assert await after(competitor_product_url=PAGE) == (False, 6, "HTTP 404")
    assert await after(competitor_product_url=f"{PAGE}-2") == (True, 0, None)
    assert await after(competitor_product_url="") == (True, 0, None)
