"""
The currency a store sells in, and which competitor prices can be compared with its products
(BUG-625, 2026-12-23).

Every competitor price was compared with the merchant's own as a bare number: 40 euros beside 44
dollars read "10% below you", in the recommendations too. A competitor price has had its currency all
along (CompetitorProduct.currency); the merchant's prices had none. A product sync notes it in the
store's settings: Shopify says it with the products, WooCommerce is asked for it. The half-hourly check
of the stores asks those that have none noted (BUG-1174, 2027-01-02): a merchant of before may never
start another sync.

A price in another currency is left out of the comparisons, not converted: the app has no exchange
rates, and a shop's price in another country is not its price in this one at the day's rate. When one
of the two currencies is not known, the prices are compared as before.

Not known is an empty CompetitorProduct.currency (2026-12-24). It used to be "USD", the column's
default: a store in Canada lost every "$49.99" from its comparisons, as US dollars.
"""

from collections.abc import Collection, Iterable
from typing import Any, NamedTuple, Protocol, TypeVar
from uuid import UUID

from sqlalchemy import and_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.competitor_product import CompetitorProduct
from models.integration import Integration, IntegrationStatus, ProductIntegrationLink
from models.product import Product
from services.price_text import can_be_compared, currency_code

STORE_CURRENCY_SETTING = "store_currency"


class CompetitorPrice(Protocol):
    """What the comparisons need of a competitor's price (a CompetitorProduct row has it)."""

    product_id: UUID
    currency: str


PriceT = TypeVar("PriceT", bound=CompetitorPrice)


class StoreOfOwner(NamedTuple):
    """One of the stores of a product's owner."""

    currency: str | None
    connected: bool  # not disconnected: a paused one counts, and one in ERROR
    linked: bool  # to the product


def store_currency(settings: Any) -> str | None:
    """The currency noted in an integration's settings."""
    return currency_code(settings.get(STORE_CURRENCY_SETTING)) if isinstance(settings, dict) else None


async def note_store_currency(db: AsyncSession, integration_id: UUID, code: str) -> None:
    """
    Note the store's currency in its settings. Does not commit.

    Locks the store's row, so it comes after the links a sync writes (see unlinked_items.unlink),
    and only when there is something to change: the pages of one sync are stored side by side.
    """
    noted = await db.execute(select(Integration.settings).where(Integration.id == integration_id))
    if store_currency(noted.scalar()) == code:
        return
    stmt = (
        select(Integration)
        .where(Integration.id == integration_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    integration = (await db.execute(stmt)).scalars().one_or_none()
    if integration is None:
        return
    synced_before_it_was_asked = integration.last_sync_at is not None and store_currency(integration.settings) is None
    if synced_before_it_was_asked and code != "USD":
        await _forget_assumed_dollars(db, integration.user_id)
    # A new dict: the JSON column does not notice a change inside the one it holds.
    integration.settings = {**(integration.settings or {}), STORE_CURRENCY_SETTING: code}


async def _forget_assumed_dollars(db: AsyncSession, user_id: UUID) -> None:
    """
    Make the currency of the merchant's competitor prices in "USD" not known: it is what was stored
    for all of them while nobody asked, and beside this store's currency they would all be left out.
    The next reading of a competitor's page stores what the page says.
    """
    own_products = select(Product.id).where(Product.user_id == user_id)
    await db.execute(
        update(CompetitorProduct)
        .where(CompetitorProduct.currency == "USD", CompetitorProduct.product_id.in_(own_products))
        .values(currency="")
        .execution_options(synchronize_session=False)
    )


def currency_of_product(stores: Collection[StoreOfOwner]) -> str | None:
    """
    The currency of a product's prices, from all the stores of its owner; None when they leave it open.

    A product has the currency of the stores it is linked to that are not disconnected; when all of
    its stores were disconnected, that of those, where its price comes from. Without a link it has the
    currency of all its owner's stores that are not disconnected. Stores that sell in different
    currencies leave it open.
    """
    linked = [store for store in stores if store.linked]
    counted = [store for store in linked or stores if store.connected] or linked
    said = {store.currency for store in counted if store.currency}
    return said.pop() if len(said) == 1 else None


async def product_currencies(db: AsyncSession, product_ids: Collection[UUID]) -> dict[UUID, str]:
    """
    The currency of the merchant's own price, per product; a product it is not known for is not in it.

    currency_of_product() has the rule.
    """
    if not product_ids:
        return {}
    rows = await db.execute(
        select(
            Product.id,
            Integration.settings[STORE_CURRENCY_SETTING].as_string(),
            Integration.status,
            ProductIntegrationLink.id,
        )
        .join(Integration, Integration.user_id == Product.user_id)
        .outerjoin(
            ProductIntegrationLink,
            and_(
                ProductIntegrationLink.product_id == Product.id, ProductIntegrationLink.integration_id == Integration.id
            ),
        )
        .where(Product.id.in_(product_ids))
    )
    stores_of: dict[UUID, set[StoreOfOwner]] = {}
    for product_id, code, status, link_id in rows.tuples():
        store = StoreOfOwner(currency_code(code), status != IntegrationStatus.DISCONNECTED, link_id is not None)
        stores_of.setdefault(product_id, set()).add(store)
    currencies = {product_id: currency_of_product(stores) for product_id, stores in stores_of.items()}
    return {product_id: code for product_id, code in currencies.items() if code}


async def comparable_prices(db: AsyncSession, prices: Iterable[PriceT]) -> list[PriceT]:
    """The competitor prices, in their order, that are not in another currency than their product's."""
    prices = list(prices)
    own = await product_currencies(db, {price.product_id for price in prices})
    return [price for price in prices if can_be_compared(price.currency, own.get(price.product_id))]
