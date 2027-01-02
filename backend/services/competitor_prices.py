# backend/services/competitor_prices.py

"""
The page of a linked competitor product: reading it, and storing what it showed.

One way for a merchant's click on "Refresh price" (POST /competitors/products/{id}/scrape) and for the job that reads
every linked page once a day (workers/tasks/competitor_tasks.py, BUG-1146). Until 2026-12-31 it was the route's own.
"""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.competitor import Competitor
from models.competitor_price_history import CompetitorPriceHistory
from models.competitor_product import CompetitorProduct
from models.product import Product
from services.competitor_scraper import ScrapeResult, competitor_scraper
from services.integration.store_currency import product_currencies


class ListingChangedError(Exception):
    """The listing is gone, or has got another address since its page was read: what the page showed is not about it."""


async def _last_entry(db: AsyncSession, listing_id: UUID) -> CompetitorPriceHistory | None:
    """The newest entry of the listing's price history: the price its page showed last."""
    stmt = (
        select(CompetitorPriceHistory)
        .where(CompetitorPriceHistory.competitor_product_id == listing_id)
        .order_by(CompetitorPriceHistory.observed_at.desc(), CompetitorPriceHistory.id.desc())
        .limit(1)
    )
    return (await db.execute(stmt)).scalars().first()


async def read_page(db: AsyncSession, listing: CompetitorProduct, competitor: Competitor) -> ScrapeResult:
    """What the listing's page shows now. Ends the session's transaction before."""
    last_entry = await _last_entry(db, listing.id)
    our_price = (await db.execute(select(Product.current_price).where(Product.id == listing.product_id))).scalar()
    ours = (await product_currencies(db, [listing.product_id])).get(listing.product_id)
    await db.commit()  # the connection goes back to the pool while the page is read (BUG-726)
    return await competitor_scraper.scrape_price(
        listing, competitor, our_product_price=our_price, last_entry=last_entry, our_currency=ours
    )


async def store_reading(
    db: AsyncSession,
    listing: CompetitorProduct,
    competitor: Competitor,
    address: str,
    page: ScrapeResult,
    *,
    typed_price_stays: bool = False,
) -> CompetitorPriceHistory | None:
    """
    Store what the page at `address` showed (a `page` that succeeded), and commit. Returns the entry it made in the
    price history: None for a price that has not changed. Raises ListingChangedError.

    A click on "Refresh price" asks for the page's own price. The daily job does not (`typed_price_stays`): a price
    typed in since the last reading stays until the page shows a new one, or each night would undo what a merchant
    has set right on a page that is misread.
    """
    # The listing as it is now, and held: a read takes up to a minute, and PATCH and DELETE do not wait for it.
    now = await db.execute(
        select(CompetitorProduct)
        .where(CompetitorProduct.id == listing.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    listing = now.scalars().first()
    if listing is None or listing.competitor_product_url != address:
        raise ListingChangedError

    competitor.consecutive_failures = 0
    competitor.last_error = None
    competitor.last_scraped_at = datetime.now(UTC)

    last_entry = await _last_entry(db, listing.id)  # another read of the page can have ended meanwhile
    history = competitor_scraper.create_price_history_record(listing, page, last_entry)
    typed_in = listing.current_price is not None and listing.last_price_update is None
    stays = typed_price_stays and typed_in and history is None

    # Also for an unchanged price: when it was read, and whether the product can be bought. Only a
    # changed price saved them, so a product sold out at the same price stayed "available".
    if history:
        db.add(history)
        listing.current_price = page.price
    elif last_entry and not stays:  # the page still has its price: one typed in, or found by a search, goes (BUG-836)
        listing.current_price = last_entry.new_price
    if not stays:
        listing.last_price_update = page.scraped_at
    listing.currency = page.currency or listing.currency
    listing.price_available = page.is_available
    listing.last_checked_at = page.scraped_at
    listing.check_failures = 0
    listing.last_check_error = None
    listing.updated_at = datetime.now(UTC)

    db.add(listing)
    db.add(competitor)
    await db.commit()
    return history


async def note_failure(db: AsyncSession, competitor: Competitor, error: str) -> None:
    """Note that a page of the competitor could not be read, and commit."""
    competitor.consecutive_failures += 1
    competitor.last_error = error
    db.add(competitor)
    await db.commit()
