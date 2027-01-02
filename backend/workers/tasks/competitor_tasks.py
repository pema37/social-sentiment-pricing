# backend/workers/tasks/competitor_tasks.py

"""
Reads every linked competitor page once a day (BUG-1146, 2026-12-31).

Until then a competitor's price was read only when the merchant pressed "Refresh price". The recommendations used it
however old it was, and the alert on competitor prices came only after such a click.

  competitors.read_prices   every ten minutes (celery_app.py): the pages nobody has looked at for a day

A run begins pages for less than three minutes and leaves the rest to the next one. It asks a shop for one page at a
time, with a pause between two, and for none that its robots.txt forbids (services/robots_txt.py). A shop that answers
"too many requests" or "unavailable", or with a robot check, is asked for no more pages in that run. What a page shows
is stored as after a merchant's click (services/competitor_prices.py). The listing notes when it was looked at last,
and why its page could not be read.
"""

import asyncio
import heapq
import logging
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import ColumnElement, and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.competitor import Competitor
from models.competitor_product import CompetitorProduct
from models.product import Product
from models.user import User
from services import competitor_prices, robots_txt
from services.competitor_scraper import ROBOT_CHECK, http_status_error, page_url
from workers.celery_app import celery_app
from workers.event_loop import run_async
from workers.task_database import get_task_session_maker

logger = logging.getLogger(__name__)

LOOK_AGAIN_AFTER = timedelta(hours=23)  # once a day, also when a run comes late
SELDOM_AFTER_FAILURES = 5  # in a row: from then on a page is looked at once a week
LOOK_SELDOM_AFTER = timedelta(days=7) - timedelta(hours=1)

READERS = 4  # pages at the same time, each of another shop
PAUSE_SECONDS = 3.0  # between two pages of a shop
# The soft time limit is 270 s, and one page takes 85 s at most: its shop's rules 25, the fetch 30, reading it 30
BEGIN_NO_PAGE_AFTER_SECONDS = 170.0
MOST_OF_A_COMPETITOR = 100  # more than a run reads of one shop, so that thousands of links do not hide the others
MOST_LISTINGS = 20_000
MOST_ERRORS = 5  # a run with this many has met a fault of ours, the database's for example

FORBIDDEN = "The shop asks robots not to read this page (robots.txt)"
# Answers of a shop that wants to be asked for no more pages now: its others wait for the next run
NO_MORE_NOW = frozenset({ROBOT_CHECK, http_status_error(429), http_status_error(503)})


@dataclass
class _Shop:
    """The pages of one shop that a run looks at, and what the run has learned about the shop."""

    host: str  # "" for the addresses that name none
    pages: deque[tuple[UUID, str]] = field(default_factory=deque)  # listing and address
    rules: robots_txt.Rules | None = None  # None until they are read, and when they cannot be
    rules_asked_for: bool = False
    failed_in_a_row: int = 0
    wants_no_more: bool = False  # in this run: see NO_MORE_NOW

    async def allows(self, address: str) -> bool:
        if not self.rules_asked_for:
            self.rules_asked_for = True
            try:
                self.rules = await robots_txt.read_rules(address) if self.host else robots_txt.EVERYTHING
            except robots_txt.RobotsTxtError:
                self.rules = None
        return self.rules is not None and self.rules.allow(address)

    def pause(self) -> float:
        """
        Seconds until the shop can be asked for another page: longer when its robots.txt wants that ("Crawl-delay";
        one page every ten minutes is the least), and twice as long after each page that it did not give.
        """
        asked_for = self.rules.pause if self.rules else 0.0
        return max(PAUSE_SECONDS, asked_for) * 2**self.failed_in_a_row


def _is_due(now: datetime) -> ColumnElement[bool]:
    looked_at = CompetitorProduct.last_checked_at
    return or_(
        looked_at.is_(None),
        and_(looked_at <= now - LOOK_AGAIN_AFTER, CompetitorProduct.check_failures < SELDOM_AFTER_FAILURES),
        looked_at <= now - LOOK_SELDOM_AFTER,
    )


def _host(address: str) -> str:
    try:
        return urlsplit(page_url(address)).netloc.rpartition("@")[2].lower()
    except ValueError:
        return ""


async def _due_shops(db: AsyncSession) -> list[_Shop]:
    """The shops with pages to look at; the shop, and of each shop the page, that has waited longest comes first."""
    listing = CompetitorProduct
    turn = func.row_number().over(
        partition_by=listing.competitor_id, order_by=(listing.last_checked_at.asc().nulls_first(), listing.id)
    )
    due = (
        select(listing.id, listing.competitor_product_url, listing.last_checked_at, turn.label("turn"))
        .join(Competitor, Competitor.id == listing.competitor_id)
        .join(Product, Product.id == listing.product_id)
        .join(User, User.id == Product.user_id)
        .where(listing.is_active, Competitor.is_active, Product.is_active, User.is_active)
        .where(listing.competitor_product_url != "", _is_due(datetime.now(UTC)))
        .subquery()
    )
    rows = await db.execute(
        select(due.c.id, due.c.competitor_product_url)
        .where(due.c.turn <= MOST_OF_A_COMPETITOR)
        .order_by(due.c.last_checked_at.asc().nulls_first(), due.c.id)
        .limit(MOST_LISTINGS)
    )
    shops: dict[str, _Shop] = {}
    for listing_id, address in rows.tuples():
        host = _host(address)
        shops.setdefault(host, _Shop(host)).pages.append((listing_id, address))
    return list(shops.values())


async def _claim(db: AsyncSession, listing_id: UUID, address: str) -> datetime | None:
    """
    Note that the listing's page is being looked at, and when. None if it has another address by now, or if another
    run or a merchant's click was here first. A run that is stopped costs the pages it was reading this day.
    """
    now = datetime.now(UTC)
    claim = (
        update(CompetitorProduct)
        .where(CompetitorProduct.id == listing_id, CompetitorProduct.competitor_product_url == address, _is_due(now))
        # A look is no change of the listing: the age of its price counts from updated_at (price_too_old)
        .values(last_checked_at=now, updated_at=CompetitorProduct.updated_at)
        .execution_options(synchronize_session=False)
    )
    claimed = (await db.execute(claim)).rowcount == 1
    await db.commit()
    return now if claimed else None


async def _note_failed_look(
    db: AsyncSession, listing: CompetitorProduct, competitor: Competitor, looked_at: datetime, reason: str
) -> bool:
    """
    Note why the page could not be read, and commit. False, and nothing is noted, if that is not news of the listing
    any more: a merchant's click has read the page meanwhile, or the listing has another address or is gone.
    """
    note = (
        update(CompetitorProduct)
        .where(CompetitorProduct.id == listing.id, CompetitorProduct.last_checked_at == looked_at)
        .values(
            check_failures=CompetitorProduct.check_failures + 1,
            last_check_error=reason[:500],
            updated_at=CompetitorProduct.updated_at,
        )
        .execution_options(synchronize_session=False)
    )
    if (await db.execute(note)).rowcount == 0:
        return False
    await competitor_prices.note_failure(db, competitor, reason)
    return True


async def _look_at_next_page(sessions: async_sessionmaker[AsyncSession], shop: _Shop) -> tuple[str, bool]:
    """How the look at the shop's next page ended, and whether the shop was asked for the page."""
    listing_id, address = shop.pages.popleft()
    async with sessions() as db:
        looked_at = await _claim(db, listing_id, address)
        if looked_at is None:
            return "looked at by another", False
        allowed = await shop.allows(page_url(address))
        listing = await db.get(CompetitorProduct, listing_id)
        competitor = await db.get(Competitor, listing.competitor_id) if listing else None
        if competitor is None or listing.competitor_product_url != address:
            return "changed meanwhile", False
        if not allowed:
            reason = robots_txt.NOT_READABLE if shop.rules is None else FORBIDDEN
            await _note_failed_look(db, listing, competitor, looked_at, reason)
            return "not allowed", False
        page = await competitor_prices.read_page(db, listing, competitor)
        if not page.success:
            shop.failed_in_a_row += 1
            shop.wants_no_more = page.error in NO_MORE_NOW
            noted = await _note_failed_look(db, listing, competitor, looked_at, page.error)
            return ("failed" if noted else "changed meanwhile"), True
        shop.failed_in_a_row = 0
        try:
            entry = await competitor_prices.store_reading(
                db, listing, competitor, address, page, typed_price_stays=True
            )
        except competitor_prices.ListingChangedError:
            return "changed meanwhile", True
        return "new price" if entry else "same price", True


async def _read_prices() -> dict[str, int]:
    """How many looks ended how, e.g. {"same price": 12, "failed": 1}."""
    sessions, loop = get_task_session_maker(), asyncio.get_running_loop()
    end = loop.time() + BEGIN_NO_PAGE_AFTER_SECONDS
    async with sessions() as db:
        shops = await _due_shops(db)
    turns = [(loop.time(), number) for number in range(len(shops))]  # a heap: when which shop can be asked again
    ended: Counter[str] = Counter()

    async def reader() -> None:
        while turns and ended["error"] < MOST_ERRORS:
            at, number = heapq.heappop(turns)
            if max(at, loop.time()) > end:
                continue  # its other pages are the next run's
            await asyncio.sleep(at - loop.time())
            shop, asked = shops[number], True
            try:
                how, asked = await _look_at_next_page(sessions, shop)
            except Exception as error:
                # The type only: a database error's text holds the row it could not write.
                logger.error("A look at a page of %r failed: %s", shop.host, type(error).__name__)
                how = "error"
            ended[how] += 1
            if shop.pages and not shop.wants_no_more:
                heapq.heappush(turns, (loop.time() + (shop.pause() if asked else 0.0), number))

    async with asyncio.TaskGroup() as readers:
        for _ in range(READERS):
            readers.create_task(reader())
    if ended:
        logger.info(
            "Competitor pages: %s; %d left for the next run",
            ", ".join(f"{count} {how}" for how, count in ended.items()),
            sum(len(shop.pages) for shop in shops),
        )
    return dict(ended)


@celery_app.task(name="competitors.read_prices")
def read_competitor_prices() -> dict[str, int]:
    """Read the linked competitor pages that nobody has looked at for a day (every ten minutes, Celery Beat)."""
    return run_async(_read_prices())
