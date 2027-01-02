"""
Every linked competitor page is read once a day (BUG-1146), as far as the shop lets robots read it (BUG-679).

Nothing read one but a merchant's click on "Refresh price", and the recommendations used the price however old it was.
The job (workers/tasks/competitor_tasks.py), what it calls and the database (SQLite) are real. In the first tests the
shops answer on the network's stand-in; in the others a stand-in says what a page shows and what a robots.txt allows.
"""

import asyncio
import importlib
import itertools
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from celery.schedules import crontab
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel

pytestmark = pytest.mark.timeout(300)

SHOP = "https://shop.example"
PAGE = f"{SHOP}/products/mug"
DAY, HOUR = timedelta(days=1), timedelta(hours=1)
OUR_NAME = "ActualPrice/1.0 (+https://getactualprice.com)"


def shows(price):
    return httpx.Response(200, html=f'<html><body><span class="price">${price}</span></body></html>')


@pytest_asyncio.fixture
async def sqlite(sqlite, tmp_path):
    """
    conftest's database in a file, where every session has a connection of its own, as the application's have.

    In memory all sessions share one connection, and the end of a session took back what another one had written and
    not committed yet: of two runs at once, both read the same page now and then.
    """
    file = tmp_path / "pages.db"
    async with sqlite.engine.connect() as connection:
        await connection.exec_driver_sql(f"VACUUM INTO '{file}'")
    engine = create_async_engine(f"sqlite+aiosqlite:///{file}", poolclass=NullPool)
    engine.dialect.colspecs = sqlite.engine.dialect.colspecs
    yield SimpleNamespace(engine=engine)
    await engine.dispose()


@pytest.fixture
def job(real_application_modules, session_factory, monkeypatch):
    module = importlib.import_module("workers.tasks.competitor_tasks")
    monkeypatch.setattr(module, "get_task_session_maker", lambda: session_factory)
    monkeypatch.setattr(module, "PAUSE_SECONDS", 0.0)
    return module


class Listings:
    """A merchant's product and the competitor pages linked to it."""

    def __init__(self, sessions, product):
        self.sessions, self.product = sessions, product
        self.Competitor = importlib.import_module("models.competitor").Competitor
        self.Listing = importlib.import_module("models.competitor_product").CompetitorProduct
        self.History = importlib.import_module("models.competitor_price_history").CompetitorPriceHistory
        self.competitor = self.Competitor(user_id=product.user_id, name="Shop", website=SHOP)

    async def add(self, *rows):
        async with self.sessions() as session:
            session.add_all(rows)
            await session.commit()

    async def link(self, address=PAGE, *, competitor=None, **fields):
        fields = {"current_price": Decimal("40.00"), "currency": "USD", "updated_at": datetime.now(UTC) - DAY} | fields
        listing = self.Listing(
            product_id=self.product.id,
            competitor_id=(competitor or self.competitor).id,
            competitor_product_name="Mug",
            competitor_product_url=address,
            **fields,
        )
        await self.add(listing)
        return listing

    async def now(self, listing):
        """The row as it is stored, and its competitor's."""
        async with self.sessions() as session:
            row = await session.get(self.Listing, listing.id)
            return row, row and await session.get(self.Competitor, row.competitor_id)

    async def change(self, listing, **values):
        async with self.sessions() as session:
            row = await session.get(self.Listing, listing.id)
            for name, value in values.items():
                setattr(row, name, value)
            await session.commit()

    async def history(self):
        async with self.sessions() as session:
            entries = (await session.execute(select(self.History).order_by(self.History.observed_at))).scalars()
            return [(entry.old_price, entry.new_price, entry.change_type) for entry in entries]


@pytest_asyncio.fixture
async def listings(real_application_modules, sqlite, session_factory, tables, user_id):
    merchant = tables.User(id=user_id, email="merchant@shop.example", username="merchant", hashed_password="x")
    product = tables.Product(user_id=user_id, name="Mug", base_price=10, current_price=10)
    made = Listings(session_factory, product)
    async with sqlite.engine.begin() as connection:
        more = [made.Competitor.__table__, made.Listing.__table__, made.History.__table__]
        await connection.run_sync(SQLModel.metadata.create_all, tables=more)
    await made.add(merchant, product)
    await made.add(made.competitor)
    made.merchant = merchant
    return made


# ---------------------------------------------------------------------------
# A shop on the network
# ---------------------------------------------------------------------------


async def test_a_page_is_read_and_its_price_stored(job, listings, network):
    listing = await listings.link()
    network.resolve("shop.example")
    network.answer("GET", f"{SHOP}/robots.txt", httpx.Response(200, text="User-agent: *\nDisallow: /cart"))
    network.answer("GET", PAGE, shows("44.00"))

    assert await job._read_prices() == {"new price": 1}

    row, competitor = await listings.now(listing)
    assert (row.current_price, row.price_available, row.check_failures, row.last_check_error) == (44, True, 0, None)
    assert row.last_checked_at == row.last_price_update > datetime.now(UTC) - HOUR
    assert competitor.last_scraped_at > datetime.now(UTC) - HOUR
    assert [new for _, new, _ in await listings.history()] == [44]
    assert [(str(request.url), request.headers["user-agent"]) for request in network.requests] == [
        (f"{SHOP}/robots.txt", OUR_NAME),
        (PAGE, OUR_NAME),
    ]
    assert await job._read_prices() == {}  # until tomorrow


async def test_a_shop_is_asked_for_the_prices_of_the_merchants_country(job, listings, network, tables):
    """A Shopify shop shows a visitor from the Netherlands euros; the merchant's own store sells in Canadian dollars."""
    store = tables.Integration(
        user_id=listings.product.user_id,
        store_url="mug-store.myshopify.com",
        access_token_encrypted=b"x",
        platform=tables.EcommercePlatform.SHOPIFY,
        status=tables.IntegrationStatus.ACTIVE,
        settings={"store_currency": "CAD"},
    )
    listing = await listings.link(currency="EUR")
    await listings.add(store)
    network.resolve("shop.example")
    network.answer("GET", f"{SHOP}/robots.txt", httpx.Response(404))
    network.answer("GET", PAGE, shows("44.00 CAD"))

    assert await job._read_prices() == {"new price": 1}

    assert [request.headers.get("cookie") for request in network.requests] == [None, "localization=CA"]
    row, _ = await listings.now(listing)
    assert (row.current_price, row.currency) == (44, "CAD")


async def test_a_page_that_the_shop_forbids_is_not_asked_for(job, listings, network):
    listing = await listings.link()
    network.resolve("shop.example")
    network.answer("GET", f"{SHOP}/robots.txt", httpx.Response(200, text="User-agent: *\nDisallow: /products/"))

    assert await job._read_prices() == {"not allowed": 1}

    row, _ = await listings.now(listing)
    assert (row.current_price, row.check_failures, row.last_check_error) == (40, 1, job.FORBIDDEN)
    assert [str(request.url) for request in network.requests] == [f"{SHOP}/robots.txt"]


async def test_a_shop_whose_rules_cannot_be_read_is_not_asked_for_pages(job, listings, network):
    first, second = await listings.link(), await listings.link(f"{SHOP}/products/cup")
    network.resolve("shop.example")
    network.answer("GET", f"{SHOP}/robots.txt", httpx.Response(503))

    assert await job._read_prices() == {"not allowed": 2}

    for listing in (first, second):
        row, _ = await listings.now(listing)
        assert row.last_check_error == "The shop's rules for robots (robots.txt) could not be read"
    assert len(network.requests) == 1


async def test_an_address_that_names_no_shop_is_a_failed_look(job, listings, network):
    nowhere, gone = await listings.link("https://[/mug"), await listings.link("https://gone.example/mug")
    reader = importlib.import_module("services.competitor_scraper")

    assert await job._read_prices() == {"failed": 2}

    assert (await listings.now(nowhere))[0].last_check_error == reader.URL_REFUSED
    assert (await listings.now(gone))[0].last_check_error == reader.HOST_UNRESOLVED


# ---------------------------------------------------------------------------
# Which pages, and when
# ---------------------------------------------------------------------------


@pytest.fixture
def pages(job, monkeypatch):
    """
    What the pages show: a price, an error, or a coroutine function to call first that returns one of these. `asked`
    lists the reads (address, when it began, when it ended); `rules` what each shop's robots.txt says.
    """
    reader = importlib.import_module("services.competitor_scraper")
    state = SimpleNamespace(shows={}, asked=[], rules={})

    async def scrape_price(listing, _competitor, **_known):
        address, began = listing.competitor_product_url, time.monotonic()
        shown = state.shows.get(address, Decimal("40.00"))
        if callable(shown):
            shown = await shown()
        state.asked.append((address, began, time.monotonic()))
        if isinstance(shown, str):
            return reader.ScrapeResult(success=False, error=shown)
        return reader.ScrapeResult(success=True, price=shown, currency="USD")

    async def read_rules(address):
        host = httpx.URL(address).host
        return job.robots_txt.parse(state.rules.get(host, ""))

    monkeypatch.setattr(job.competitor_prices.competitor_scraper, "scrape_price", scrape_price)
    monkeypatch.setattr(job.robots_txt, "read_rules", read_rules)
    return state


@pytest.mark.parametrize(
    ("looked_at", "failures", "due"),
    [
        (None, 0, True),
        (23 * HOUR - timedelta(minutes=5), 0, False),
        (23 * HOUR + timedelta(minutes=5), 0, True),
        (23 * HOUR + timedelta(minutes=5), 4, True),
        (23 * HOUR + timedelta(minutes=5), 5, False),
        (6 * DAY, 5, False),
        (7 * DAY, 5, True),
    ],
)
async def test_when_a_page_is_looked_at_again(job, listings, pages, looked_at, failures, due):
    await listings.link(last_checked_at=looked_at and datetime.now(UTC) - looked_at, check_failures=failures)

    await job._read_prices()

    assert bool(pages.asked) is due


@pytest.mark.parametrize("without", ["listing", "competitor", "product", "merchant", "address"])
async def test_what_the_merchant_has_switched_off_is_not_looked_at(job, listings, pages, without):
    listing = await listings.link("" if without == "address" else PAGE)
    row = {"listing": listing, "competitor": listings.competitor, "product": listings.product}.get(
        without, listings.merchant
    )
    if without != "address":
        async with listings.sessions() as session:
            (await session.get(type(row), row.id)).is_active = False
            await session.commit()

    assert await job._read_prices() == {}
    assert pages.asked == []


async def test_the_page_that_has_waited_longest_comes_first(job, listings, pages):
    now = datetime.now(UTC)
    for name, looked_at in (("b", now - 2 * DAY), ("never", None), ("a", now - 3 * DAY)):
        await listings.link(f"{SHOP}/{name}", last_checked_at=looked_at)

    await job._read_prices()

    assert [address for address, _, _ in pages.asked] == [f"{SHOP}/never", f"{SHOP}/a", f"{SHOP}/b"]


def pauses(asked, shop=SHOP):
    """The time between the end of each read of a shop's pages and the beginning of the next one."""
    reads = [(began, ended) for address, began, ended in asked if address.startswith(shop)]
    return [later - earlier for (_, earlier), (later, _) in itertools.pairwise(reads)]


async def test_a_shop_is_asked_for_one_page_at_a_time(job, listings, pages, monkeypatch):
    monkeypatch.setattr(job, "PAUSE_SECONDS", 0.05)
    shops = [f"https://{name}.example" for name in ("one", "two", "three")]
    all_three = asyncio.Barrier(3)

    async def with_the_other_shops():
        async with asyncio.timeout(60):
            await all_three.wait()  # it never ends if the shops wait for each other
        return Decimal("44.00")

    for shop, page in itertools.product(shops, range(3)):
        await listings.link(f"{shop}/{page}")
        pages.shows[f"{shop}/{page}"] = with_the_other_shops

    assert await job._read_prices() == {"new price": 9}

    for shop in shops:
        assert len(pauses(pages.asked, shop)) == 2 and min(pauses(pages.asked, shop)) >= 0.05


@pytest.mark.parametrize(
    ("rules", "shown", "least"),
    [("", Decimal("40.00"), [0.05, 0.05]), ("Crawl-delay: 0.2", Decimal("40.00"), [0.2, 0.2]), ("", "x", [0.1, 0.2])],
    ids=["ours", "the shop's own", "after failures"],
)
async def test_the_pause_between_two_pages(job, listings, pages, monkeypatch, rules, shown, least):
    monkeypatch.setattr(job, "PAUSE_SECONDS", 0.05)
    pages.rules["shop.example"] = f"User-agent: *\n{rules}"
    for page in range(3):
        await listings.link(f"{SHOP}/{page}")
        pages.shows[f"{SHOP}/{page}"] = shown

    await job._read_prices()

    assert all(pause >= wanted for pause, wanted in zip(pauses(pages.asked), least, strict=True))


@pytest.mark.parametrize("answer", ["HTTP 429", "HTTP 503", "The shop showed a robot check instead of the page"])
async def test_a_shop_that_wants_no_more_requests_is_left_alone_until_the_next_run(job, listings, pages, answer):
    for address in (*(f"{SHOP}/{page}" for page in range(3)), *(f"https://other.example/{page}" for page in range(3))):
        await listings.link(address)
    pages.shows[f"{SHOP}/0"] = pages.shows[f"{SHOP}/1"] = pages.shows[f"{SHOP}/2"] = answer

    def asked():
        return [address for address, _, _ in pages.asked if address.startswith(SHOP)]

    assert await job._read_prices() == {"failed": 1, "new price": 3}
    assert len(asked()) == 1

    await job._read_prices()

    assert len(set(asked())) == 2  # its next page


@pytest.mark.parametrize(("begin_until", "pause", "read"), [(60, 3600, 1), (-1, 0, 0)])
async def test_what_a_run_has_no_time_for_is_the_next_ones(job, listings, pages, monkeypatch, begin_until, pause, read):
    for page in range(5):
        await listings.link(f"{SHOP}/{page}")

    with monkeypatch.context() as short:
        short.setattr(job, "BEGIN_NO_PAGE_AFTER_SECONDS", begin_until)
        short.setattr(job, "PAUSE_SECONDS", pause)
        await job._read_prices()
    assert len(pages.asked) == read

    assert await job._read_prices() == {"new price": 5 - read}
    assert len({address for address, _, _ in pages.asked}) == 5


async def test_a_shop_with_more_links_than_a_run_reads_hides_no_other(job, listings, pages, monkeypatch):
    monkeypatch.setattr(job, "MOST_OF_A_COMPETITOR", 2)
    monkeypatch.setattr(job, "MOST_LISTINGS", 3)
    other = listings.Competitor(user_id=listings.product.user_id, name="Other", website="https://other.example")
    await listings.add(other)
    for page in range(4):
        await listings.link(f"{SHOP}/{page}", last_checked_at=datetime.now(UTC) - (9 - page) * DAY)
    await listings.link("https://other.example/mug", competitor=other, last_checked_at=datetime.now(UTC) - 2 * DAY)

    await job._read_prices()

    assert sorted(address for address, _, _ in pages.asked) == [
        "https://other.example/mug",
        f"{SHOP}/0",
        f"{SHOP}/1",
    ]


async def test_two_runs_at_once_read_each_page_once(job, listings, pages):
    for page in range(4):
        await listings.link(f"{SHOP}/{page}")

    ended = await asyncio.gather(job._read_prices(), job._read_prices())

    assert sum(run.get("new price", 0) for run in ended) == 4
    assert len(pages.asked) == 4


# ---------------------------------------------------------------------------
# What is stored
# ---------------------------------------------------------------------------


async def test_a_failed_look_says_why_and_leaves_the_price_its_age(job, listings, pages):
    listing = await listings.link()
    before, _ = await listings.now(listing)
    pages.shows[PAGE] = "HTTP 403"

    assert await job._read_prices() == {"failed": 1}

    row, competitor = await listings.now(listing)
    assert (row.check_failures, row.last_check_error, row.current_price) == (1, "HTTP 403", 40)
    assert row.last_checked_at > datetime.now(UTC) - HOUR
    assert (row.updated_at, row.last_price_update) == (before.updated_at, None)
    assert (competitor.consecutive_failures, competitor.last_error) == (1, "HTTP 403")
    assert await listings.history() == []


async def test_a_page_that_can_be_read_again_is_a_daily_one_again(job, listings, pages):
    listing = await listings.link(
        check_failures=7, last_check_error="HTTP 403", last_checked_at=datetime.now(UTC) - 8 * DAY
    )

    assert await job._read_prices() == {"new price": 1}

    row, competitor = await listings.now(listing)
    assert (row.check_failures, row.last_check_error, competitor.last_error) == (0, None, None)
    assert row.updated_at > datetime.now(UTC) - HOUR


async def test_a_price_that_has_not_changed_is_noted_as_read(job, listings, pages):
    listing = await listings.link()
    await job._read_prices()
    await listings.change(listing, last_checked_at=datetime.now(UTC) - DAY, updated_at=datetime.now(UTC) - 6 * DAY)

    assert await job._read_prices() == {"same price": 1}

    row, _ = await listings.now(listing)
    assert min(row.last_checked_at, row.updated_at, row.last_price_update) > datetime.now(UTC) - HOUR
    assert len(await listings.history()) == 1


@pytest.mark.parametrize(("typed", "then"), [("35.00", 35), (None, 40)], ids=["a-price", "taken-out"])
async def test_a_price_typed_in_stays_until_the_page_shows_a_new_one(job, listings, pages, typed, then):
    listing = await listings.link()
    a_day_later = {"last_checked_at": datetime.now(UTC) - DAY}
    assert await job._read_prices() == {"new price": 1}  # 40.00
    await listings.change(  # what PATCH stores
        listing, current_price=typed and Decimal(typed), last_price_update=None, updated_at=datetime.now(UTC) - 8 * DAY
    )

    await listings.change(listing, **a_day_later)
    assert await job._read_prices() == {"same price": 1}

    row, _ = await listings.now(listing)
    assert (row.current_price, row.price_too_old) == (then, False)
    assert (row.last_price_update is None) is bool(typed)  # the card dates only a price that its page has shown

    pages.shows[PAGE] = Decimal("44.00")
    await listings.change(listing, **a_day_later)
    assert await job._read_prices() == {"new price": 1}

    row, _ = await listings.now(listing)
    assert row.current_price == 44 and row.last_price_update
    assert await listings.history() == [(None, 40, "initial"), (40, 44, "increase")]


async def test_what_an_old_page_shows_is_not_the_new_ones_price(job, listings, pages):
    listing = await listings.link()

    async def gets_another_address():
        await listings.change(listing, competitor_product_url=f"{SHOP}/cup", current_price=None, last_checked_at=None)
        return Decimal("44.00")

    pages.shows[PAGE] = gets_another_address
    assert await job._read_prices() == {"changed meanwhile": 1}
    row, _ = await listings.now(listing)
    assert (row.current_price, row.last_checked_at, await listings.history()) == (None, None, [])

    assert await job._read_prices() == {"new price": 1}
    assert pages.asked[-1][0] == f"{SHOP}/cup"


@pytest.mark.parametrize("shown", [Decimal("44.00"), "HTTP 404"])
@pytest.mark.parametrize("with_its_competitor", [False, True])
async def test_a_listing_that_goes_while_its_page_is_read(job, listings, pages, shown, with_its_competitor):
    listing = await listings.link()

    async def goes():
        async with listings.sessions() as session:
            await session.delete(await session.get(listings.Listing, listing.id))
            await session.flush()
            if with_its_competitor:
                await session.delete(await session.get(listings.Competitor, listings.competitor.id))
            await session.commit()
        return shown

    pages.shows[PAGE] = goes

    assert await job._read_prices() == {"changed meanwhile": 1}
    assert await listings.history() == []


async def test_a_click_that_read_the_page_meanwhile_is_right(job, listings, pages):
    listing = await listings.link()

    async def is_read_by_the_merchant():
        await listings.change(listing, last_checked_at=datetime.now(UTC), last_check_error=None, current_price=41)
        return "timed out"

    pages.shows[PAGE] = is_read_by_the_merchant

    assert await job._read_prices() == {"changed meanwhile": 1}
    row, competitor = await listings.now(listing)
    assert (row.check_failures, row.last_check_error, row.current_price) == (0, None, 41)
    assert (competitor.consecutive_failures, competitor.last_error) == (0, None)


async def test_a_fault_of_ours_does_not_stop_the_others(job, listings, pages, caplog):
    async def breaks():
        raise RuntimeError("the row (40.00, 'secret')")

    listing = await listings.link()
    await listings.link(f"{SHOP}/cup")
    pages.shows[PAGE] = breaks

    assert await job._read_prices() == {"error": 1, "new price": 1}
    assert "A look at a page of 'shop.example' failed: RuntimeError" in caplog.text
    assert "secret" not in caplog.text
    assert (await listings.now(listing))[0].check_failures == 0


async def test_a_run_that_only_meets_faults_ends(job, listings, pages):
    async def breaks():
        raise RuntimeError

    for page in range(9):
        await listings.link(f"{SHOP}/{page}")
        pages.shows[f"{SHOP}/{page}"] = breaks

    assert await job._read_prices() == {"error": job.MOST_ERRORS}


# ---------------------------------------------------------------------------
# The schedule
# ---------------------------------------------------------------------------


def test_it_is_scheduled(job):
    celery_app = importlib.import_module("workers.celery_app").celery_app
    entry = celery_app.conf.beat_schedule["read-competitor-prices"]
    assert celery_app.tasks[entry["task"]].name == "competitors.read_prices"
    assert entry["schedule"] == crontab(minute="7,17,27,37,47,57")


def test_a_run_ends_before_its_time_limit(job):
    """What the last page can take: the rules of its shop, the fetch and the reading (each has its own deadline)."""
    reader = importlib.import_module("services.competitor_scraper")
    safe_fetch = importlib.import_module("core.safe_fetch")
    settings = importlib.import_module("core.config").settings
    rules = safe_fetch.LOOKUP_TIMEOUT_SECONDS + job.robots_txt.SECONDS
    page = reader.competitor_scraper.timeout + reader.PAGE_READ_SECONDS
    assert job.BEGIN_NO_PAGE_AFTER_SECONDS + rules + page < settings.CELERY_TASK_SOFT_TIME_LIMIT
