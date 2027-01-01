"""
A competitor listing that gets a new address (BUG-1144).

PATCH /competitors/products/{id} kept what the old page had shown. The next check measured the new page's
first price against it: the history noted a drop or a restock that no page had shown, and a price far from
the old page's was refused as an anomaly at every check. The route and the database (SQLite) are real; what
the pages show is given.
"""

import importlib
import importlib.util
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from sqlmodel import SQLModel

pytestmark = pytest.mark.timeout(300)

ROUTE_FILE = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "competitors" / "products.py"
OLD_PAGE = "https://shop.example/old"
NEW_PAGE = "https://shop.example/new"
READ_ON_THE_OLD_PAGE = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture(scope="module")
def route(real_application_modules):
    spec = importlib.util.spec_from_file_location("competitor_listing_new_address_route", ROUTE_FILE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # pydantic looks up the module of PaginatedResponse[...]
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[spec.name]
    return module


@pytest_asyncio.fixture
async def shop(route, sqlite, db, tables, user_id, make_app, session_factory):
    """A listing whose page has shown 40.00 and "sold out"; `change` is the PATCH, `check` reads a page."""
    async with sqlite.engine.begin() as connection:
        more = [route.Competitor.__table__, route.CompetitorProduct.__table__]
        await connection.run_sync(SQLModel.metadata.create_all, tables=more)
    product = tables.Product(user_id=user_id, name="Mug", base_price=10, current_price=10)
    competitor = route.Competitor(user_id=user_id, name="Shop", website="https://shop.example")
    listing = route.CompetitorProduct(
        product_id=product.id,
        competitor_id=competitor.id,
        competitor_product_name="Mug",
        competitor_product_url=OLD_PAGE,
        current_price=Decimal("40.00"),
        currency="USD",
        last_price_update=READ_ON_THE_OLD_PAGE,
        price_available=False,
    )
    db.add_all([product, competitor, listing])
    await db.commit()
    client = make_app(route, session=session_factory, user=SimpleNamespace(id=user_id))

    async def change(**fields):
        answer = await client.patch(f"/api/v1/integrations/products/{listing.id}", json=fields)
        assert answer.status_code == 200, answer.text
        await db.refresh(listing)
        return answer.json()

    async def check(price):
        """What POST /competitors/products/{id}/scrape does with a page that shows this price."""
        page = f'<html><body><span class="price">${price}</span></body></html>'.encode()
        fetched = importlib.import_module("core.safe_fetch").FetchResult(
            200, listing.competitor_product_url, httpx.Headers({"content-type": "text/html; charset=utf-8"}), page
        )
        scraper = importlib.import_module("services.competitor_scraper").CompetitorScraperService()
        scraper._fetch_page = AsyncMock(return_value=fetched)
        read = await scraper.scrape_price(listing, competitor)
        return read, scraper.create_price_history_record(listing, read)

    return SimpleNamespace(listing=listing, change=change, check=check)


@pytest.mark.parametrize("price", ["20.00", "400.00", "2.00"], ids=["near", "ten-times", "a-twentieth"])
async def test_the_first_price_of_a_new_page_begins_the_history(shop, price):
    answer = await shop.change(competitor_product_url=NEW_PAGE)
    assert (answer["current_price"], answer["last_price_update"], answer["price_available"]) == (None, None, True)

    read, entry = await shop.check(price)

    assert (read.success, read.error, read.price) == (True, None, Decimal(price))
    assert (entry.change_type, entry.old_price, entry.change_amount) == ("initial", None, None)
    assert entry.scraped_url == NEW_PAGE


async def test_a_price_that_a_search_found_for_the_old_page_goes_too(shop, db):
    """As POST /competitors/match/auto-link stores one: the page itself was never read."""
    shop.listing.last_price_update = None
    db.add(shop.listing)
    await db.commit()

    answer = await shop.change(competitor_product_url=NEW_PAGE)

    assert (answer["current_price"], answer["last_price_update"]) == (None, None)
    read, entry = await shop.check("400.00")
    assert (read.success, entry.change_type) == (True, "initial")


async def test_an_address_after_none_does_not_bring_back_the_old_price(shop):
    await shop.change(competitor_product_url="")

    answer = await shop.change(competitor_product_url=NEW_PAGE)

    assert (answer["current_price"], answer["last_price_update"], answer["price_available"]) == (None, None, True)


async def test_a_price_that_comes_with_the_new_address_is_kept(shop):
    """Typed in for the new page, as when a listing is made: it is shown until the page is read."""
    answer = await shop.change(competitor_product_url=NEW_PAGE, current_price="35.00")

    assert (answer["current_price"], answer["last_price_update"]) == ("35.00", None)
    _read, entry = await shop.check("20.00")
    assert (entry.change_type, entry.old_price) == ("initial", None)


@pytest.mark.parametrize(
    "fields",
    [
        {"competitor_product_url": OLD_PAGE, "competitor_product_name": "Blue mug"},
        {"notes": "seen in the shop"},
        {"competitor_product_url": ""},
    ],
    ids=["the-same-address", "a-note", "no-address-any-more"],
)
async def test_without_another_page_what_was_read_stays(shop, fields):
    await shop.change(**fields)

    kept = (shop.listing.current_price, shop.listing.last_price_update, shop.listing.price_available)
    assert (kept[0], kept[1].date(), kept[2]) == (Decimal("40.00"), READ_ON_THE_OLD_PAGE.date(), False)


async def test_a_typed_in_price_stays_when_an_address_is_added(shop, db):
    """No page showed it: it is the merchant's word on this competitor's price."""
    shop.listing.competitor_product_url, shop.listing.last_price_update = "", None
    db.add(shop.listing)
    await db.commit()

    answer = await shop.change(competitor_product_url=NEW_PAGE)

    assert Decimal(answer["current_price"]) == Decimal("40.00")
