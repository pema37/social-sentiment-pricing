"""The daily look at competitor pages (BUG-1146) on a real PostgreSQL: its migration, two runs at once, a merchant's
change in the middle of one.

On SQLite, where the job's other tests run (tests/integration_security/test_competitor_prices_read_daily.py), no two
transactions write at the same moment. The server is the one of tests/test_r3b_newdb_init_db.py: a PostgreSQL that only
these tests use, and without its programs (initdb, pg_ctl) they are skipped.
"""

# ruff: noqa: F811

import asyncio
from datetime import UTC, datetime
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.competitor import Competitor
from models.competitor_product import CompetitorProduct
from models.product import Product
from models.user import User
from services.competitor_scraper import ScrapeResult
from services.robots_txt import EVERYTHING
from tests.test_a_post_is_stored_once import alembic, store
from tests.test_an_item_is_linked_once import has_to_wait
from tests.test_r3b_newdb_init_db import database, server  # noqa: F401  fixtures
from workers.tasks import competitor_tasks

pytestmark = [pytest.mark.slow, pytest.mark.timeout(600)]

MIGRATION, THE_ONE_BEFORE = "competitor_checks_001", "links_once_001"
COLUMNS = """
    SELECT column_name, data_type, character_maximum_length, is_nullable, column_default
    FROM information_schema.columns
    WHERE table_name = 'competitor_products'
      AND column_name IN ('last_checked_at', 'check_failures', 'last_check_error')
    ORDER BY column_name
"""


def set_up(database, *addresses: str) -> list[CompetitorProduct]:
    """A new database with a merchant's product and one listing of a competitor for each address."""
    returned, output = database.run("init_db.py")
    assert returned == 0, output
    merchant = User(email="merchant@example.com", hashed_password="not-a-hash")
    product = Product(user_id=merchant.id, name="Mug", current_price=Decimal("10.00"))
    competitor = Competitor(user_id=merchant.id, name="Shop", website="https://shop.example")
    listings = [
        CompetitorProduct(
            product_id=product.id,
            competitor_id=competitor.id,
            competitor_product_name="Mug",
            competitor_product_url=address,
            current_price=Decimal("40.00"),
        )
        for address in addresses
    ]
    store(database, merchant, product, competitor, *listings)
    return listings


def test_the_migration_makes_the_columns_of_the_model(database):
    set_up(database, "https://shop.example/mug")
    of_the_model = database.sql(COLUMNS)
    assert len(of_the_model) == 3
    database.sql(f"UPDATE alembic_version SET version_num = '{MIGRATION}'")  # whatever came after it

    alembic(database, "downgrade", THE_ONE_BEFORE)
    assert database.sql(COLUMNS) == []
    database.sql("ALTER TABLE competitor_products ADD last_checked_at timestamptz")  # by hand: no migration made one
    alembic(database, "upgrade", MIGRATION)

    assert database.sql(COLUMNS) == of_the_model
    looked_at = "SELECT last_checked_at, check_failures, last_check_error, current_price FROM competitor_products"
    assert database.sql(looked_at) == [(None, 0, None, Decimal("40.00"))]


def test_a_table_that_somebody_reads_for_long_is_left_as_it_is(database):
    """Who waits for a table holds up everybody after it: the migration gives up, and start.sh tries it again."""
    set_up(database)
    database.sql(f"UPDATE alembic_version SET version_num = '{MIGRATION}'")
    alembic(database, "downgrade", THE_ONE_BEFORE)
    reader = database.connect()
    reader.autocommit = False
    reader.cursor().execute("SELECT count(*) FROM competitor_products")

    returned, output = database.run("alembic", "upgrade", MIGRATION)
    reader.close()

    assert returned != 0
    assert "lock timeout" in output
    assert (database.sql(COLUMNS), database.holds()[2]) == ([], [(THE_ONE_BEFORE,)])


@pytest_asyncio.fixture
async def job(database, monkeypatch):
    """The job on this database, with shops that let everything be read and a page that shows 44.00."""
    url = database.environment["DATABASE_URL"].replace("postgresql://", "postgresql+asyncpg://")
    engine = create_async_engine(url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    asked = []

    async def read_rules(_address):
        return EVERYTHING

    async def scrape_price(listing, _competitor, our_product_price=None, last_entry=None):
        asked.append(listing.competitor_product_url)
        await asyncio.sleep(0)
        return ScrapeResult(success=True, price=Decimal("44.00"), currency="USD")

    monkeypatch.setattr(competitor_tasks, "get_task_session_maker", lambda: sessions)
    monkeypatch.setattr(competitor_tasks, "PAUSE_SECONDS", 0.0)
    monkeypatch.setattr(competitor_tasks.robots_txt, "read_rules", read_rules)
    monkeypatch.setattr(competitor_tasks.competitor_prices.competitor_scraper, "scrape_price", scrape_price)
    yield asked
    await engine.dispose()


async def test_two_runs_at_once_read_each_page_once(database, job):
    """All of one competitor, whose row every read and every failure writes as well."""
    addresses = [f"https://shop{shop}.example/{page}" for shop in range(4) for page in range(5)]
    set_up(database, *addresses)

    ended = await asyncio.gather(competitor_tasks._read_prices(), competitor_tasks._read_prices())

    assert sorted(job) == sorted(addresses)
    assert sum(run.get("new price", 0) for run in ended) == len(addresses)
    assert "error" not in {how for run in ended for how in run}
    assert database.sql("SELECT count(*), count(DISTINCT competitor_product_id) FROM competitor_price_history") == [
        (len(addresses), len(addresses))
    ]
    assert database.sql(
        "SELECT DISTINCT current_price, check_failures, last_checked_at = last_price_update FROM competitor_products"
    ) == [(Decimal("44.00"), 0, True)]


async def test_a_run_waits_for_the_merchants_change_and_sees_it(database, job, monkeypatch):
    """The merchant has given the listing another address, and that is not committed yet when its page is read."""
    set_up(database, "https://shop.example/mug")
    change = database.connect()
    change.autocommit = False

    async def scrape_price(_listing, _competitor, our_product_price=None, last_entry=None):
        change.cursor().execute(
            "UPDATE competitor_products SET competitor_product_url = 'https://shop.example/cup', last_checked_at = NULL"
        )
        return ScrapeResult(success=True, price=Decimal("44.00"), currency="USD")

    monkeypatch.setattr(competitor_tasks.competitor_prices.competitor_scraper, "scrape_price", scrape_price)
    run = asyncio.create_task(competitor_tasks._read_prices())
    await has_to_wait(database, run)
    change.commit()
    change.close()

    assert await run == {"changed meanwhile": 1}
    assert database.sql("SELECT competitor_product_url, current_price, last_checked_at FROM competitor_products") == [
        ("https://shop.example/cup", Decimal("40.00"), None)
    ]
    assert database.sql("SELECT count(*) FROM competitor_price_history") == [(0,)]


async def test_a_failure_leaves_the_age_of_the_price(database, job, monkeypatch):
    [listing] = set_up(database, "https://shop.example/mug")

    async def scrape_price(_listing, _competitor, our_product_price=None, last_entry=None):
        return ScrapeResult(success=False, error="HTTP 403")

    monkeypatch.setattr(competitor_tasks.competitor_prices.competitor_scraper, "scrape_price", scrape_price)
    began = datetime.now(UTC)

    assert await competitor_tasks._read_prices() == {"failed": 1}

    [(updated_at, looked_at, failures, error)] = database.sql(
        "SELECT updated_at, last_checked_at, check_failures, last_check_error FROM competitor_products"
    )
    assert (updated_at, failures, error) == (listing.updated_at, 1, "HTTP 403")
    assert looked_at >= began
