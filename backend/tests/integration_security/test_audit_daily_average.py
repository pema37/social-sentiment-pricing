"""
The competitors' average price that the retrospective audit compares each day with (BUG-681).

The price history has an entry only where a competitor's page showed another price than before. A day's average was
that of the entries of the day: with one product at 10 and another at 100, the day on which the first went to 12 had
"12", and so had all days until the next change. A product whose competitors kept their prices had no audit at all. The
service and the database (SQLite) are real; the merchant is the one of test_store_currency.py.
"""
# ruff: noqa: F811

import importlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlmodel import SQLModel

from tests.integration_security.test_store_currency import merchant, modules, sqlite  # noqa: F401  fixtures

pytestmark = pytest.mark.timeout(300)

NOW = datetime(2026, 12, 31, 12, tzinfo=UTC)
DAY = timedelta(days=1)


@pytest.fixture
async def shops(merchant, sqlite):
    """shops(product, price, *entries, currency="") links a product of another shop; an entry: (days ago, old, new, ...)."""
    Shop = importlib.import_module("models.competitor").Competitor
    Listing = importlib.import_module("models.competitor_product").CompetitorProduct
    Entry = importlib.import_module("models.competitor_price_history").CompetitorPriceHistory
    async with sqlite.engine.begin() as connection:
        tables = [Shop.__table__, Listing.__table__, Entry.__table__]
        await connection.run_sync(SQLModel.metadata.create_all, tables=tables)

    async def link(product, price, *entries, currency=""):
        shop = Shop(user_id=merchant.id, name=f"Shop {price}", website="https://shop.example")
        listing = Listing(
            product_id=product,
            competitor_id=shop.id,
            competitor_product_name="Mug",
            competitor_product_url="https://shop.example/mug",
            current_price=price and Decimal(price),
            currency=currency,
        )
        history = [
            Entry(
                competitor_product_id=listing.id,
                observed_at=NOW - ago * DAY,
                old_price=old and Decimal(old),
                new_price=Decimal(new),
                **more,
            )
            for ago, old, new, more in entries
        ]
        async with merchant.sessions() as session:
            for rows in ([shop], [listing], history):  # each before the next, which points at it
                session.add_all(rows)
                await session.flush()
            await session.commit()

    return link


async def averages(merchant, product, days=4):
    """The average of each of the last days, the oldest first, as the audit has it. None: there is no audit."""
    service = importlib.import_module("services.retrospective_audit_service").RetrospectiveAuditService
    async with merchant.sessions() as session:
        row = await session.get(merchant.tables.Product, product)
        audit = await service(session, merchant.id)._audit_single_product(row, NOW - (days - 1) * DAY, NOW, 1)
    return audit and [float(day.competitor_avg_price) for day in audit.daily_gaps]


async def test_each_day_counts_every_linked_product(merchant, shops):
    product = await merchant.product()
    await shops(product, "14.00", (30, None, "10.00", {}), (2, "10.00", "12.00", {}), (1, "12.00", "14.00", {}))
    await shops(product, "100.00", (30, None, "100.00", {}))

    assert await averages(merchant, product) == [55, 56, 57, 57]


async def test_competitors_that_kept_their_prices_are_compared_too(merchant, shops):
    read, typed_in = await merchant.product(), await merchant.product()
    await shops(read, "20.00", (30, None, "20.00", {}))
    await shops(typed_in, "30.00")  # no page has shown it: it has no history

    assert await averages(merchant, read) == [20] * 4
    assert await averages(merchant, typed_in) == [30] * 4


async def test_the_days_before_the_first_entry(merchant, shops):
    known, first_read = await merchant.product(), await merchant.product()
    await shops(known, "10.00", (1, "8.00", "10.00", {}))
    await shops(first_read, "10.00", (1, None, "10.00", {}))

    assert await averages(merchant, known) == [8, 8, 10, 10]
    assert await averages(merchant, first_read) == [10] * 4


async def test_of_two_changes_on_a_day_the_last_one_counts(merchant, shops):
    product = await merchant.product()
    await shops(product, "9.00", (9, None, "10.00", {}), (1.2, "10.00", "7.00", {}), (1, "7.00", "9.00", {}))

    assert await averages(merchant, product) == [10, 10, 9, 9]


async def test_what_no_customer_could_buy_and_what_is_in_another_currency_does_not_count(merchant, shops):
    product = await merchant.product()
    await shops(
        product,
        "11.00",
        (9, None, "1500.00", {"currency": "JPY"}),
        (8, None, "10.00", {"currency": "USD"}),
        (2, "10.00", "5.00", {"currency": "USD", "is_available": False}),
        (1, "5.00", "11.00", {"currency": "USD"}),
        currency="USD",
    )

    assert await averages(merchant, product) == [10, 10, 11, 11]


@pytest.mark.parametrize("price", [None, "0.00"])
async def test_without_any_price_there_is_no_audit(merchant, shops, price):
    product = await merchant.product()
    await shops(product, price)

    assert await averages(merchant, product) is None


async def test_a_product_without_a_price_does_not_count(merchant, shops):
    product = await merchant.product()
    await shops(product, "20.00")
    await shops(product, None)

    assert await averages(merchant, product) == [20] * 4
