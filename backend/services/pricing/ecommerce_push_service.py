# backend/services/pricing/ecommerce_push_service.py
"""
E-commerce Push Service - Handles pushing prices to connected platforms.

Supports multi-platform: pushes to ALL active integrations for a product.

PATCHED (2026-02-21):
- Added missing db.commit() after updating link metadata on successful push
- Fixed Decimal → float type mismatch on external_price assignment
- Moved imports to module level
- Reuse cached service instances instead of re-instantiating per push

FIXED (2026-03-29): AP-003 — Two push bugs resolved:

BUG 4 — overall_success = len(successful) > 0 meant a partial failure
  (Shopify fails, WooCommerce succeeds) was reported as overall success,
  causing recommendation.status = APPLIED even though one platform never
  received the update. Fixed: overall_success = len(failed) == 0.
  Policy: ALL platforms must succeed. Any failure = push failure.

BUG 5 — UNAUTHORIZED from shopify_pricing.py was mapped to generic
  "API_ERROR" error_code, indistinguishable from a network error.
  Fixed: UNAUTHORIZED result gets its own branch in _push_to_platform()
  with reconnect-CTA language in the error string, and the aggregate
  result surfaces error_code = "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
  when any platform fails with a scope/auth error.

FIXED (2026-12-11): BUG-323 — push_price() decided "reconnect required" from the
  word "reconnect" in a platform's error text: a token the store rejected with
  HTTP 401 (text "HTTP 401") was reported as a plain push failure, and any other
  failure whose text held the word asked the merchant to reconnect. The per-link
  result of an UNAUTHORIZED answer now carries error_code INVALID_CREDENTIALS
  (as price_push_service gives it), and push_price() decides from that code.
FIXED (2026-12-11): pricing-r2-5 — the text of an unexpected exception (a
  database error carries SQL and its parameters) is no longer returned:
  the result's error reaches the merchant through the API and the failure note.
FIXED (2026-12-11): pricing-r3-1 — the result's platform named the platform once per
  variant link ("shopify, shopify, ..."): 6 Shopify variants overflowed
  price_recommendations.applied_to_platform (VARCHAR(50)) and the apply's final commit
  failed after every store had taken the price. Each platform is named once now.
FIXED (2026-12-11): pricing-r3-2 / audit-r2-1 — every push sent the product's one price
  to all its variant links, overwriting the variants that had another price. When the
  links to push disagree on the store price, nothing is pushed: VARIANT_PRICES_DIFFER.
FIXED (2026-12-11): pricing-r3-10 — a stored token that cannot be decrypted (Bug 313.01)
  is a credentials failure (INVALID_CREDENTIALS, so CREDENTIALS_INVALID_RECONNECT_REQUIRED):
  reconnecting the store stores a token under the current key. It was ALL_PLATFORMS_FAILED.
FIXED (2026-12-11): push_price() pushes the links oldest first (created_at, then id). Its
  query had no ORDER BY, so the order of the pushes and of the platform names in the result
  ("shopify, woocommerce" or "woocommerce, shopify") followed the database's row order.
FIXED (2026-12-16): push-a — a store that refused the update for its rate limit (a
  RATE_LIMITED answer: Shopify's THROTTLED, a 429) was an API_ERROR link and the push
  ALL_PLATFORMS_FAILED ("Check your store and try again"). The store ran nothing of the
  update, which can be sent again later: the link is RATE_LIMITED, and the push is
  STORE_RATE_LIMITED, with a fixed text that says to try again later, when every link was
  rate limited. A push that another link took stays ALL_PLATFORMS_FAILED: that store has the
  new price, and once a product sync records it a retry is refused as VARIANT_PRICES_DIFFER.
  _push_to_platform logs an unexpected exception with its type only: logger.exception sent
  its frames, which hold the decrypted access token (BUG-497).
FIXED (2026-12-23): BUG-824 — a linked store whose connection is in ERROR was left out without
  a word. A product linked to that store only was "not linked to your store", and one linked to
  a second store too was pushed to that one and counted as applied, while the store in ERROR
  kept the old price. Such a push fails now (INTEGRATION_NOT_ACTIVE), before any store is called.
FIXED (2026-12-24): BUG-930 — once every store has the price, a failed write of the links' push
  data no longer undoes it. The write has a savepoint of its own, after the pushes. When only that
  write fails, the push is a success, and its caller writes the data after its commit
  (record_links_after_commit). METADATA_FLUSH_FAILED is left for a transaction that is lost.
FIXED (2026-12-29): BUG-012 — no store is called when the access token of a linked store cannot be
  had: the others got a price it could not take. One whose saved credentials only a reconnect replaces
  is set to ERROR (record_stores_to_reconnect, after the caller's rollback), as only then the merchant
  can reconnect it. Any other failure to get a token no longer asks for a reconnect.
FIXED (2026-12-24): BUG-913 — the detail of each link that took the price names its store (store_url), and
  name_stores_that_took_the_price() puts those that took the price into every failure's text.
FIXED (2026-12-30): BUG-674 — a link whose store price is not known counted as one with another price, and
  the merchant was told to change prices that can be the same. It is VARIANT_PRICE_UNKNOWN now.
"""

import contextlib
import logging
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from sqlalchemy import or_, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.encryption import decrypt_token
from models.integration import (
    EcommercePlatform,
    Integration,
    IntegrationStatus,
    ProductIntegrationLink,
)
from models.product import Product
from services.integration.base import (
    EcommerceService,
    PriceUpdateRequest,
    PriceUpdateResult,
)
from services.integration.exceptions import CredentialsInvalidError
from services.integration.shopify_service import ShopifyService
from services.integration.stored_credentials import (
    LostCredentials,
    credential_reader,
    record_reconnect_required,
)
from services.integration.token_manager import TokenRefreshUnavailableError, get_access_token
from services.integration.woocommerce_service import WooCommerceService

logger = logging.getLogger(__name__)

# The per-link error_code of a store that refused the credentials (an UNAUTHORIZED answer:
# a token rejected, or a missing write scope). Same code as price_push_service.
INVALID_CREDENTIALS = "INVALID_CREDENTIALS"

# What a result says in place of an unexpected exception's own text.
_UNEXPECTED_ERROR = "Unexpected error while pushing the price to the store"

# push-a (2026-12-16): the per-link error_code of a store that refused the update for its
# rate limit (a RATE_LIMITED answer: Shopify's THROTTLED, an HTTP 429). The store ran nothing
# of it, and it can be sent again later. Same code and text as price_push_service.
RATE_LIMITED = "RATE_LIMITED"
_RATE_LIMITED_TEXT = "The store refused the update: too many requests"
# push_price()'s error_code when every link was rate limited, so no store took the price: a
# failure to retry later, not a failed update. Its error is the fixed text below, for the merchant.
STORE_RATE_LIMITED = "STORE_RATE_LIMITED"
STORE_RATE_LIMITED_MESSAGE = (
    "Your store is limiting how fast ActualPrice can send it changes, so the new price could not be applied. "
    "Wait a few minutes, then try again."
)

# BUG-824 (2026-12-23): push_price()'s error_code when the connection of a linked store is in
# ERROR, and what the merchant is told. One text for every reason, because the store's card names it:
# credentials the store refused, its rate limit, no answer. The last two can pass by themselves, and
# the health poll (every 30 minutes, workers/celery_app.py) then sets the store ACTIVE again. A store
# that is gone for good blocks the product's other stores until it is disconnected.
INTEGRATION_NOT_ACTIVE = "INTEGRATION_NOT_ACTIVE"
INTEGRATION_NOT_ACTIVE_MESSAGE = (
    "The price was not changed, because the connection to a store this product is linked to has a problem. "
    "The Integrations page shows what is wrong. ActualPrice checks the connection again every 30 minutes. "
    "If the problem stays, reconnect the store there, or disconnect it if you no longer use it."
)

# pricing-r3-2 / audit-r2-1: the answer when a product's store links (its variants, or its
# stores) disagree on the price. ActualPrice keeps one price per product; pushing it to every
# link would overwrite the variants that have another.
VARIANT_PRICES_DIFFER = "VARIANT_PRICES_DIFFER"
VARIANT_PRICES_DIFFER_MESSAGE = (
    "This product's variants have different prices in your store, so ActualPrice can't apply one price "
    "to all of them. Change these prices in your store."
)
# BUG-674: the answer when the prices that are known agree, but one is not: a link made by hand while
# its store could not be asked, or an item without a price.
VARIANT_PRICE_UNKNOWN = "VARIANT_PRICE_UNKNOWN"
VARIANT_PRICE_UNKNOWN_MESSAGE = (
    "ActualPrice does not know yet what this product or one of its variants costs in your store, so it can't "
    "apply the new price. Sync the store under Integrations, then try again. If it has no price in your store, "
    "set one there first."
)
# What the merchant is told, for each error_code of one_price_refusal().
ONE_PRICE_REFUSALS = {
    VARIANT_PRICES_DIFFER: VARIANT_PRICES_DIFFER_MESSAGE,
    VARIANT_PRICE_UNKNOWN: VARIANT_PRICE_UNKNOWN_MESSAGE,
}
# BUG-930: every store took the price, but the transaction that records it is lost.
METADATA_FLUSH_FAILED = "METADATA_FLUSH_FAILED"
METADATA_FLUSH_FAILED_MESSAGE = "The store took the new price, but ActualPrice could not record the push. Try again."

# BUG-913: how the names of the stores that took the price begin, in the text of a failed push.
STORES_WITH_THE_NEW_PRICE = "Stores that already have the new price:"

# Store prices at most this far apart count as one price.
_SAME_PRICE_TOLERANCE = Decimal("0.01")


def _store_price(value) -> Decimal | None:
    """A link's store price as an exact decimal (a float as it prints: 10.01, not
    10.0099999...); None when it is unknown or not a number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        price = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return price if price.is_finite() else None


def one_price_refusal(store_prices: Iterable) -> str | None:
    """
    Why one price cannot be pushed to all of a product's store links, as an error_code: of their
    store prices (ProductIntegrationLink.external_price), those that are known are more than 0.01
    apart (VARIANT_PRICES_DIFFER), or else one is unknown (VARIANT_PRICE_UNKNOWN). None when it can;
    one link takes any price.
    """
    prices = [_store_price(price) for price in store_prices]
    if len(prices) <= 1:
        return None
    known = [price for price in prices if price is not None]
    if known and max(known) - min(known) > _SAME_PRICE_TOLERANCE:
        return VARIANT_PRICES_DIFFER
    return VARIANT_PRICE_UNKNOWN if len(known) < len(prices) else None


def _products_by_store(links: list[ProductIntegrationLink]) -> dict[str, list[str]]:
    """{integration id: [the product's ids in that store]}: one id for all the variants of a product there."""
    stores: dict[str, list[str]] = {}
    for link in links:
        products = stores.setdefault(str(link.integration_id), [])
        if link.external_product_id not in products:
            products.append(link.external_product_id)
    return stores


def name_stores_that_took_the_price(message: str, push: dict) -> str:
    """
    `message`, what the merchant is told of the failed `push`, and the stores (their addresses, in
    the order of the pushes) that took the price before another link failed: they keep it, and
    ActualPrice keeps the old one (AP-003).
    """
    if push.get("error_code") == METADATA_FLUSH_FAILED:  # its text says that the store has the price
        return message
    took = [detail.get("store_url") for detail in push.get("details") or [] if detail.get("success")]
    stores = list(dict.fromkeys(store for store in took if store))
    if not stores:
        return message
    return f"{message} {STORES_WITH_THE_NEW_PRICE} {', '.join(stores)}. ActualPrice kept the old price."


async def write_push_to_links(
    db: AsyncSession, product_id: UUID, link_ids: list[UUID], values: dict, *, keep_newer: bool = False
) -> bool:
    """
    Write what a push leaves on the product's links (last_price_push_at, external_price, ...), in a savepoint:
    when the write fails, the caller's transaction keeps what it held. False then. Never raises an
    Exception: the store has the price. keep_newer: a link with the data of a later push keeps it.
    """
    statement = update(ProductIntegrationLink).where(ProductIntegrationLink.id.in_(link_ids)).values(**values)
    if keep_newer:
        pushed_at = ProductIntegrationLink.last_price_push_at
        statement = statement.where(or_(pushed_at.is_(None), pushed_at < values["last_price_push_at"]))
        statement = statement.execution_options(synchronize_session=False)
    try:
        async with db.begin_nested():
            await db.execute(statement)
    except Exception as e:
        logger.warning(
            f"Product {product_id}: every store took the new price, but the push data of its "
            f"{len(link_ids)} store link(s) could not be written: {type(e).__name__}"
        )
        return False
    return True


async def record_links_after_commit(db: AsyncSession, push: dict) -> bool:
    """
    Write the push data a successful push_price() could not write (its "unrecorded_links"), once its
    caller has committed the price. Best effort, in a transaction of its own. False when it failed
    again; the session may need a rollback then. The product is no longer locked, so another push may
    have written its data by now: that stays.
    """
    unrecorded = push.get("unrecorded_links")
    if not unrecorded:
        return True
    try:
        written = await write_push_to_links(db, **unrecorded, keep_newer=True)
        if written:
            await db.commit()
    except Exception as e:
        logger.warning(f"The push data of the links could not be committed: {type(e).__name__}")
        return False
    return written


async def record_stores_to_reconnect(db: AsyncSession, push: dict) -> None:
    """
    Set the stores a failed push_price() names in "reconnect" to ERROR, once its caller has rolled the
    new price back (BUG-012): the merchant is asked to reconnect them, and only a store in ERROR can
    be reconnected. Commits. Never raises: the health poll finds what could not be recorded.
    """
    lost = push.get("reconnect")
    if not lost:
        return
    try:
        for store in lost:
            await record_reconnect_required(db, store)
        await db.commit()
    except Exception as e:
        logger.warning(f"Could not record that {len(lost)} store(s) have to be reconnected: {type(e).__name__}")
        with contextlib.suppress(Exception):
            await db.rollback()


def _links_that_take_prices(product_id: UUID):
    """The product's enabled links to stores that are active or in error."""
    return (
        select(ProductIntegrationLink)
        .join(Integration, ProductIntegrationLink.integration_id == Integration.id)
        .where(ProductIntegrationLink.product_id == product_id)
        .where(ProductIntegrationLink.sync_enabled)
        .where(Integration.status.in_((IntegrationStatus.ACTIVE, IntegrationStatus.ERROR)))
    )


async def has_store(db: AsyncSession, product_id: UUID) -> bool:
    """Whether the product has a link that push_price() would send its price to."""
    return (await db.execute(_links_that_take_prices(product_id).limit(1))).first() is not None


class EcommercePushService:
    """Handles pushing price updates to e-commerce platforms."""

    def __init__(self, db: AsyncSession):
        self.db = db
        # Per-instance service cache — prevents shared circuit breaker across merchants
        self._services: dict[EcommercePlatform, EcommerceService] = {}

    def _get_service(self, platform: EcommercePlatform) -> EcommerceService:
        """Get the appropriate e-commerce service (cached per instance)."""
        if platform not in self._services:
            if platform == EcommercePlatform.SHOPIFY:
                self._services[platform] = ShopifyService()
            elif platform == EcommercePlatform.WOOCOMMERCE:
                self._services[platform] = WooCommerceService()
            else:
                raise ValueError(f"Unsupported platform: {platform}")
        return self._services[platform]

    async def push_price(self, product: Product, *, compare_at_price: float | None = None) -> dict:
        """
        Push price update to ALL connected e-commerce platforms.

        AP-003: overall_success requires ALL platforms to succeed.
        A partial success (one platform ok, one fails) is reported as
        failure so recommendation.status never reaches APPLIED unless
        every linked platform confirmed the price change.

        pricing-r3-2: when the product has more than one link to push and their store
        prices differ by more than 0.01, no store is called and the result is
        VARIANT_PRICES_DIFFER; VARIANT_PRICE_UNKNOWN when only a price is not known (BUG-674).

        BUG-824: no store is called either when the connection of a linked store is in ERROR
        (INTEGRATION_NOT_ACTIVE): its last check failed, so it may well refuse the price. A store
        that is paused or disconnected is left out, and the others take the price.

        BUG-012: nor is a store called when the access token of a linked store cannot be had. The
        stores that only a reconnect helps are in "reconnect", for record_stores_to_reconnect().

        A failed push's error_code: CREDENTIALS_INVALID_RECONNECT_REQUIRED when a store refused
        the credentials or its saved ones cannot be read, else STORE_RATE_LIMITED (its error
        STORE_RATE_LIMITED_MESSAGE, a fixed text) when every link was refused for the store's rate
        limit, so no store took the price (push-a), else ALL_PLATFORMS_FAILED (a link that took the
        price and another rate limited included).

        BUG-930: when every store took the price and only the links' push data could not be
        written, the push is a success and carries "unrecorded_links", for
        record_links_after_commit(). METADATA_FLUSH_FAILED: the transaction itself is lost, and
        with it the price the caller wrote (rolled back here).

        Args:
            compare_at_price: optional compare-at price sent with the price to every link.

        Returns:
            dict with success status, platforms pushed (each platform named once), and details; of a
            success also "applied_in", the stores that took the price (_products_by_store), for its outcome
        """
        product_id = product.id  # read now: a lost transaction expires the instance
        try:
            # Get ALL the product's enabled links to stores that are active or in error, oldest
            # first (created_at, then id: the order PriceSyncService chooses a product's link by),
            # so the pushes, and the platform names of the result, come in the same order whatever
            # order the rows are stored in.
            stmt = (
                _links_that_take_prices(product_id)
                .order_by(ProductIntegrationLink.created_at.asc(), ProductIntegrationLink.id.asc())
                # The caller may have loaded one before it waited for another push of this product.
                .execution_options(populate_existing=True)
            )
            result = await self.db.execute(stmt)
            links = list(result.scalars().all())

            if not links:
                logger.warning(f"Product {product_id} not linked to any ACTIVE platform")
                return {
                    "platform": None,
                    "success": False,
                    "error": "Product not linked to any active platform",
                    "error_code": "NO_ACTIVE_INTEGRATION_LINK",
                }

            # BUG-824: every linked store has to take the price (AP-003), and one whose last check
            # failed may well not. Decided before any store is called: a price that only some of
            # them took makes the next push end in VARIANT_PRICES_DIFFER.
            stores = await self._linked_stores(links)
            in_error = [store.id for store in stores if store.status == IntegrationStatus.ERROR]
            if in_error:
                logger.warning(
                    f"Product {product_id}: nothing pushed, the connection of a linked store is in error "
                    f"(integration {', '.join(map(str, in_error))})"
                )
                return {
                    "platform": None,
                    "success": False,
                    "error": INTEGRATION_NOT_ACTIVE_MESSAGE,
                    "error_code": INTEGRATION_NOT_ACTIVE,
                    "platforms_pushed": 0,
                    "platforms_failed": 0,
                }

            # BUG-012: the same for a store whose access token cannot be had.
            without_token, reconnect = [], []
            for store in stores:
                try:
                    await self._access_token(store)
                except Exception as e:
                    without_token.append(self._no_token(store, e))
                    if isinstance(e, CredentialsInvalidError):
                        reconnect.append(LostCredentials(store.id, store.access_token_encrypted))
            if without_token:
                why = "; ".join(f"{detail['platform']}: {detail['error']}" for detail in without_token)
                return {
                    "platform": None,
                    "success": False,
                    "error": f"Platform push failed: {why}",
                    "error_code": "CREDENTIALS_INVALID_RECONNECT_REQUIRED" if reconnect else "ALL_PLATFORMS_FAILED",
                    "platforms_pushed": 0,
                    "platforms_failed": len(without_token),
                    "details": without_token,
                    "reconnect": reconnect,
                }

            # pricing-r3-2 / audit-r2-1: the product's one price would overwrite the variants
            # (or stores) that have another. Decided before any store is called.
            refusal = one_price_refusal(link.external_price for link in links)
            if refusal:
                logger.warning(
                    f"Product {product_id}: its {len(links)} store links do not share one price ({refusal}); "
                    f"nothing pushed"
                )
                return {
                    "platform": None,
                    "success": False,
                    "error": ONE_PRICE_REFUSALS[refusal],
                    "error_code": refusal,
                    "platforms_pushed": 0,
                    "platforms_failed": 0,
                }

            # Push to EACH active platform/variant link. The compare-at price is passed only
            # when there is one: an applied recommendation's call stays (product, link).
            extra = {} if compare_at_price is None else {"compare_at_price": compare_at_price}
            link_ids, new_price = [link.id for link in links], float(product.current_price)
            applied_in = _products_by_store(links)
            push_results = []
            for link in links:
                single_result = await self._push_to_platform(product, link, **extra)
                push_results.append(single_result)

            # Aggregate results
            successful = [r for r in push_results if r["success"]]
            failed = [r for r in push_results if not r["success"]]

            # AP-003 BUG 4 FIX: ALL platforms must succeed.
            # Previously len(successful) > 0 let partial failures through,
            # causing APPLIED status even when Shopify never got the update.
            overall_success = len(failed) == 0

            # AP-003 BUG 5: surface UNAUTHORIZED specifically so the frontend
            # shows a reconnect CTA instead of a generic "push failed" message.
            # BUG-323: decided by the per-link code, not by a word in the error text.
            unauthorized_failures = [r for r in failed if r.get("error_code") == INVALID_CREDENTIALS]

            # pricing-r3-1: each platform once, in the order of the pushes ("shopify",
            # "shopify, woocommerce"): one name per variant link overflowed applied_to_platform.
            platforms_pushed = list(dict.fromkeys(r["platform"] for r in successful))
            platforms_failed = [f"{r['platform']}: {r['error']}" for r in failed]

            if overall_success:
                push = {
                    "platform": ", ".join(platforms_pushed),
                    "success": True,
                    "platforms_pushed": len(successful),
                    "platforms_failed": 0,
                    "details": push_results,
                    "applied_in": applied_in,
                }
                # Not committed here: the caller commits the price, its history row, the links'
                # push data and the recommendation's status together. Written only now that every
                # store has the price: a push that failed at one link is rolled back by its caller.
                now = datetime.now(UTC)
                values = {"last_price_push_at": now, "external_price": new_price, "updated_at": now}
                if compare_at_price is not None:
                    values["external_compare_at_price"] = float(compare_at_price)
                if not await write_push_to_links(self.db, product_id, link_ids, values):
                    try:
                        await self.db.execute(text("SELECT 1"))
                    except Exception as e:
                        logger.error(
                            f"Product {product_id}: every store took the new price, but the transaction that "
                            f"records it is lost ({type(e).__name__})"
                        )
                        with contextlib.suppress(Exception):
                            await self.db.rollback()
                        return {
                            "platform": None,
                            "success": False,
                            "error": METADATA_FLUSH_FAILED_MESSAGE,
                            "error_code": METADATA_FLUSH_FAILED,
                            "details": push_results,
                        }
                    push["unrecorded_links"] = {"product_id": product_id, "link_ids": link_ids, "values": values}
                return push
            else:
                error = f"Platform push failed: {'; '.join(platforms_failed)}"
                if unauthorized_failures:
                    error_code = "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
                elif not successful and all(r.get("error_code") == RATE_LIMITED for r in failed):
                    # push-a: every link was refused for the store's rate limit, so no store
                    # changed anything and the same push can be sent again later; the merchant
                    # is told so (a fixed text). A push that another link took is not this: that
                    # store has the new price, so it stays ALL_PLATFORMS_FAILED.
                    error_code = STORE_RATE_LIMITED
                    error = STORE_RATE_LIMITED_MESSAGE
                else:
                    error_code = "ALL_PLATFORMS_FAILED"
                return {
                    "platform": ", ".join(platforms_pushed) if platforms_pushed else None,
                    "success": False,
                    "error": error,
                    "error_code": error_code,
                    "platforms_pushed": len(successful),
                    "platforms_failed": len(failed),
                    "details": push_results,
                }

        except Exception:
            logger.exception(f"Error pushing to e-commerce for product {product_id}")
            return {
                "platform": None,
                "success": False,
                "error": _UNEXPECTED_ERROR,
                "error_code": "EXCEPTION",
            }

    async def _linked_stores(self, links: list[ProductIntegrationLink]) -> list[Integration]:
        """The stores of these links as they are now. Read again, because the caller may hold the row it
        loaded before (POST /integrations/{id}/push-price does)."""
        stores = [
            await self.db.get(Integration, integration_id, populate_existing=True)
            for integration_id in dict.fromkeys(link.integration_id for link in links)
        ]
        return [store for store in stores if store is not None]

    async def _access_token(self, integration: Integration) -> str:
        """The token to call this store with. CredentialsInvalidError: only a reconnect gives it one."""
        return await get_access_token(self.db, integration, decrypt=credential_reader(integration, decrypt_token))

    def _no_token(self, integration: Integration, error: Exception) -> dict:
        """The detail of a push to a store whose access token cannot be had."""
        # The exception's type only is logged, never a token.
        if isinstance(error, TokenRefreshUnavailableError):
            # FIXED (2026-12-15): the Shopify token expired and could not be refreshed
            # just now. Transient, so not INVALID_CREDENTIALS: the push fails as
            # ALL_PLATFORMS_FAILED and can be tried again, without a reconnect prompt.
            logger.warning(f"The Shopify token of integration {integration.id} could not be refreshed yet")
            text, code = "Could not refresh the store's access token just now", "TOKEN_REFRESH_UNAVAILABLE"
        elif isinstance(error, CredentialsInvalidError):
            # pricing-r3-10 (Bug 313.01): a token stored under another ENCRYPTION_KEY, or no
            # token. Reconnecting the store stores one under the current key, so this is a
            # credentials failure (until 2026-12-11: TOKEN_DECRYPT_FAILED, which made the push
            # ALL_PLATFORMS_FAILED).
            logger.error(f"Could not use the saved credentials of integration {integration.id}: reconnect required")
            text, code = "Failed to decrypt store credentials", INVALID_CREDENTIALS
        else:
            logger.error(f"No access token for integration {integration.id}: {type(error).__name__}")
            text, code = "Could not use the store's credentials just now", "CREDENTIAL_ERROR"
        return {"platform": integration.platform.value, "success": False, "error": text, "error_code": code}

    async def _push_to_platform(
        self,
        product: Product,
        link: ProductIntegrationLink,
        *,
        compare_at_price: float | None = None,
    ) -> dict:
        """Push price update to a single e-commerce platform/variant link."""
        link_id = link.id
        try:
            integration = await self.db.get(Integration, link.integration_id)

            if not integration:
                return {
                    "platform": "unknown",
                    "success": False,
                    "error": "Integration not found",
                    "error_code": "INTEGRATION_NOT_FOUND",
                }

            platform_name = integration.platform.value

            if integration.status != IntegrationStatus.ACTIVE:
                return {
                    "platform": platform_name,
                    "success": False,
                    "error": f"Integration status: {integration.status.value}",
                    "error_code": "INTEGRATION_INACTIVE",
                }

            try:
                access_token = await self._access_token(integration)
            except Exception as e:
                return self._no_token(integration, e)

            # Build price update request (includes variant_id for variant-level targeting)
            request = PriceUpdateRequest(
                external_product_id=link.external_product_id,
                external_variant_id=link.external_variant_id,
                new_price=float(product.current_price),
                compare_at_price=compare_at_price,
            )

            try:
                service = self._get_service(integration.platform)
            except ValueError:
                return {
                    "platform": platform_name,
                    "success": False,
                    "error": "Unsupported platform",
                    "error_code": "UNSUPPORTED_PLATFORM",
                }

            response = await service.update_price(
                store_url=integration.store_url,
                access_token=access_token,
                request=request,
            )

            if response.result == PriceUpdateResult.SUCCESS:
                # push_price() writes the links' push data once every link took the price.
                return {
                    "platform": platform_name,
                    "success": True,
                    "store_url": integration.store_url,
                    "link_id": str(link_id),
                    "external_id": link.external_product_id,
                    "external_variant_id": link.external_variant_id,
                    "new_price": float(product.current_price),
                    "old_price": response.old_price,
                }

            elif response.result == PriceUpdateResult.UNAUTHORIZED:
                # AP-003 BUG 5 FIX: scope error (write_products missing) or
                # token revoked. The INVALID_CREDENTIALS code (BUG-323: until
                # 2026-12-11 the word "reconnect" in the text) makes push_price()
                # set error_code = CREDENTIALS_INVALID_RECONNECT_REQUIRED, and
                # the frontend renders the correct action for the merchant.
                logger.warning(
                    f"Price push UNAUTHORIZED for integration {integration.id} "
                    f"({platform_name}): {response.logged_as or response.error}. "
                    "Merchant may need to reconnect to grant write_products scope."
                )
                return {
                    "platform": platform_name,
                    "success": False,
                    "error": response.error or "The store refused the stored credentials — reconnect required",
                    "error_code": INVALID_CREDENTIALS,
                }

            elif response.result == PriceUpdateResult.RATE_LIMITED:
                # push-a (2026-12-16): the store's rate limit. It ran nothing of the update,
                # which can be sent again later: RATE_LIMITED (it was API_ERROR), with a fixed
                # text; the store client's is logged. Nothing is recorded on the link.
                logger.warning(
                    f"Price push RATE_LIMITED for integration {integration.id} ({platform_name}), "
                    f"nothing changed in the store, it can be pushed again later: "
                    f"{response.logged_as or response.error}"
                )
                return {
                    "platform": platform_name,
                    "success": False,
                    "external_id": link.external_product_id,
                    "external_variant_id": link.external_variant_id,
                    "error": _RATE_LIMITED_TEXT,
                    "error_code": RATE_LIMITED,
                }

            else:
                logger.warning(
                    f"Price push failed for integration {integration.id} ({platform_name}): "
                    f"{response.logged_as or response.error}"
                )
                return {
                    "platform": platform_name,
                    "success": False,
                    "external_id": link.external_product_id,
                    "external_variant_id": link.external_variant_id,
                    "error": response.error,
                    "error_code": "API_ERROR",
                }

        except Exception as e:
            # The exception's type only (push-a, BUG-497): no exc_info, whose frames (this one and
            # the store client's) hold the decrypted access token, and no exception text.
            logger.error(f"Error pushing to platform for link {link_id}: {type(e).__name__}")
            return {
                "platform": "unknown",
                "success": False,
                "error": _UNEXPECTED_ERROR,
                "error_code": "EXCEPTION",
            }
