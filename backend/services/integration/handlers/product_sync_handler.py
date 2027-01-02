# backend/services/integration/handlers/product_sync_handler.py

"""
Product Sync Handler

Contains the business logic for syncing products from external platforms.
Uses repositories for data access - keeps business logic separate from DB operations.

Key features:
- One link per variant (not per product)
- Sibling variant check before creating new Products
- Explicit field ownership (PLATFORM_OWNED vs SSP_OWNED)
- Never overwrites SSP-owned fields during sync
- Paginates through external products with batched commits
- Tracks sync progress with cursors

PATCHED (2026-02-21):
- Variant-aware sync: one link per variant, not per product
- Removed SKU fallback matching — uses external IDs only
- Never overwrites current_price during sync (pricing engine owns it)
- Batched commits per page instead of per product
- Tracks (product_id, variant_id) tuples for deletion detection

PATCHED (2026-02-22):
- Explicit field ownership separation (PLATFORM_OWNED_FIELDS / SSP_OWNED_FIELDS)
- SKU: only set on create, never overwrite merchant's value
- base_price: now synced from Shopify (Shopify-owned anchor price)
- _update_existing respects field ownership strictly

PATCHED (2026-03-26): 303.02 — links are always written with sync_enabled=True,
  on create and on update (a link disabled by an earlier sync is re-enabled
  when its variant shows up again).

ADDED (2026-03-28): upsert_products() — accepts a pre-fetched list of
  ExternalProduct objects and upserts them in bulk. Called by the parallel
  chunk tasks in sync_tasks.py. Each chunk task fetches its own page from
  Shopify and passes the result here so the handler only owns DB logic,
  not pagination.

RESTORED (2026-11-30): merge ec8e55c (2026-03-26) resolved a conflict with a
  pre-2026-02-21 copy of this file and silently dropped the 2026-02-21 and
  2026-02-22 patches. They are re-applied here, together with the two later
  changes (303.02 and upsert_products). The repositories are now imported from
  their own modules: services.integration.repositories stopped re-exporting
  them on 2026-02-10, so the package-level import made this module fail with
  ImportError.

PATCHED (2026-12-11):
- BUG-324: a store variant with no link of its own adopts the merchant's product
  with the same SKU when no active link of this store holds that product (linked
  through the usual link + update path), instead of creating a second product
  that uq_products_user_id_sku rejects. A product with that SKU that is linked to
  another item of the store is an error for that store product only.
- upsert_products runs each product in a SAVEPOINT: a product the database
  refuses no longer leaves the session unusable for the rest of the chunk.
- sync_all_products stops with SyncError when a page brings no product it has not
  seen (a store answering the same page again would be paged forever), after
  MAX_SYNC_PAGES pages, and before unlinking more than MASS_UNLINK_MIN links that
  are more than half of the active ones (unless the merchant confirmed it: confirm_missing).

PATCHED (2026-12-11, round 2b):
- workers-r2-1 / missed-1: a routine sync no longer adopts the merchant's product by SKU.
  The adoption above re-linked products the merchant had unlinked (the unlink routes delete
  the link row), linked products that are linked to another store, and merged unrelated
  SKU-less products of two WooCommerce stores through the generated SKU
  "WOOCOMMERCE-<post id>". A store product whose SKU belongs to an existing product without a
  link to it is now skipped and counted (ProductSkippedError, `skipped`); nothing is re-linked.
  Only a handler made with adopt_by_sku=True (a sync the merchant started to relink the store's
  products) adopts, and then only for a real store SKU, never a generated one, and only a
  product without an active link to another store.
- OQ4: sync_all_products runs every product in a SAVEPOINT of its own too (upsert_products):
  one product's error costs that product only, not the whole one-pass sync.
- missed-2: the mass-unlink guard counts a link in the form migration cbc9741ade41 gave
  WooCommerce links (variant id = product id) as seen when the store returned that product
  without variants.

PATCHED (2026-12-14, after the round-2b review):
- upsert_products lets Celery's SoftTimeLimitExceeded through (an Exception, raised from a
  signal handler wherever the task's code runs; since 2026-12-24 run_async makes it a
  cancellation): the SAVEPOINT loop counted it as a product
  that could not be saved, and the one-pass sync ran on past the limit and reported success
  (chunks had always swallowed it; their task now retries them for it).
- The mass-unlink guard counts store items, not links: a product still linked as (X, X) has
  a second active link, (X, None), once the sync has linked it in its own form, and the guard
  compared the missing count with that doubled number (a migrated store was refused only when
  more than two thirds of it was missing).
- A skipped store product without variants keeps a link in the (X, X) form: its (X, None)
  replacement was rolled back with it, and disable_missing, which compares raw keys, took
  the old link for gone.
- A token that cannot be decrypted (decrypt_token's ValueError: an ENCRYPTION_KEY mismatch,
  Bug 313.01, or a placeholder) is reported as CredentialsInvalidError: the merchant has to
  reconnect, and the sync task records it as it records a token the store refuses.

PATCHED (2026-12-21, sync-a):
- BUG-576: a link that already exists gets its variant's own compare-at price, as a new link
  does (a product without variants: the product's own). _update_existing stored the product's
  value (Shopify's is its first variant's) on every variant's link, the adopted ones included.
- A failed fetch ends the sync with SyncError(FETCH_FAILED_MESSAGE), a fixed text: the
  SyncError's text is the integration's error_message, shown on the store's card, and it ended
  with the store client's own error. The log names the failure by a code. A fetch the store
  refused for its credentials (HTTP 401), or WooCommerce keys that cannot be read, raises
  CredentialsInvalidError instead: the sync task records the reconnect state for it.
- BUG-573 (decided): the merchant's relink (adopt_by_sku) may adopt through a SKU made from a
  Shopify store's id ("SHOPIFY-<variant id>"): Shopify's ids are unique across all shops, so
  it can only name this store's own item, whose product an earlier sync made (the products of
  a store reconnected by deleting its integration and running OAuth again). Never through one
  made from a WooCommerce post id, and never in a routine sync.

PATCHED (2026-12-21, sync-b):
- Decided: a sync that saved no product while at least one could not be saved (SKIP_NOT_SAVED)
  ends with SyncError(NOTHING_SAVED_MESSAGE), before it unlinks anything. It ended as a
  success with 0 products. Skips of the other kinds alone (a SKU conflict) do not fail it.

PATCHED (2026-12-23, sync-c):
- The chunk tasks (sync_tasks._sync_chunk) end a failed fetch through _raise_fetch_failure too.
  Its log line no longer names sync_all_products.

PATCHED (2026-12-23), the prices of a product that is known already:
- BUG-641: base_price follows one variant, the one the product got its price from (its oldest
  link). Each variant wrote its own price in turn, so every sync after the first left the last
  variant's as the base price, and the app showed a price change nobody had made.
- BUG-643: a product stored while the store had no price for it (a WooCommerce draft) takes the
  first price the store has for it, as a new product does. Its current_price stayed 0.
- updates_base_price=False, for the product webhooks (SyncService.sync_single_product).

PATCHED (2026-12-23), the rest of BUG-573: a Shopify item without a SKU is looked for under both
SKUs a sync may have made for it, "SHOPIFY-<variant id>" and "SHOPIFY-<product id>". This handler
made the second kind until 64fab63 (the only kind before 2026-02-21, and what staging and
production still made on 2026-12-23), and nothing looked for it: the relink, and a routine sync
too, stored such an item as a second product and left the first one without a link.

PATCHED (2026-12-23), BUG-575: an item the merchant unlinked stays unlinked (unlinked_items.py).
It was linked again through the item's other variants. Only the merchant's relink links it.

PATCHED (2026-12-23), what the store no longer has:
- BUG-655: a chunked sync unlinks it too, at its end (unlink_gone), by the one-pass sync's rules.
- BUG-574: confirm_missing, the merchant's word that so many linked products are gone. A store that
  replaced most of its products could never sync again. The new items take the places of the old
  ones (links_replacements).
- A link made or changed while the sync ran is not missing: a product created meanwhile was linked by
  its webhook, and the end of the sync unlinked it.
- BUG-656: nor is a link of a product whose answer may lack variants (_may_lack_variants). Since
  2026-12-24 the Shopify client reads all variants of a product, so one with 250 or more loses the
  links of variants it no longer has, too.

PATCHED (2026-12-24), BUG-666: WooCommerce's products are read by page number. When one is deleted
meanwhile, those behind it move up, and the first of the next page is then on the page that was read
already: the sync took it for deleted and turned its link off. The store is now asked about the products
its pages did not have before that (_ask_about_missing).

PATCHED (2026-12-30), a second product for an item whose product the merchant has already:
- BUG-676: "MUG-1" in the store and "mug-1" here are one SKU to the relink. A routine sync and a webhook
  imported such an item as a new product. They leave it out now, as one with the very same SKU.
- BUG-678: the relink looked for a note about the item's first variant only (unlinked_items). When that one
  is new in the store, the notes about the others say which product the item belongs to.

PATCHED (2026-12-31), BUG-680: an item that a webhook or another sync stored while this one was at it is
looked up once more, and updated. It counted as "not saved", or as one whose SKU another item of the store has.
"""

import logging
import re
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from datetime import UTC, datetime
from typing import NoReturn
from uuid import UUID

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.encryption import decrypt_token
from models.integration import EcommercePlatform, Integration, ProductIntegrationLink
from models.product import Product
from services.integration.token_manager import get_access_token

from ..base import EcommerceService
from ..exceptions import CredentialsInvalidError
from ..replaced_products import is_replacing_products, note_replacing_products
from ..repositories.link_repo import LinkRepository
from ..repositories.product_repo import ProductRepository
from ..schemas import ExternalProduct
from ..shopify_service import ShopifyService
from ..store_currency import currency_code, note_store_currency
from ..stored_credentials import credential_reader, take_back_an_earlier_reconnect
from ..unlinked_items import (
    UnlinkedItem,
    forget_items,
    of_deleted_products,
    product_unlinked_from,
    store_item,
    unlinked_store_items,
)
from ..woocommerce_service import ERROR_CREDENTIALS_UNREADABLE, WooCommerceService

logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════════════════
# FIELD OWNERSHIP
#
# Defines which system "owns" each Product field during sync.
# Platform-owned fields are updated from Shopify/WooCommerce on every sync.
# SSP-owned fields are NEVER touched by sync — they belong to the merchant
# or the pricing engine.
#
# This prevents the class of bugs where a sync silently overwrites data
# that the merchant or pricing engine intentionally set.
# ═══════════════════════════════════════════════════════════════════════════════

# Updated from Shopify/WooCommerce on every sync
PLATFORM_OWNED_FIELDS = {
    "name",  # Product title — always matches Shopify
    "base_price",  # Merchant's list price — pricing engine anchor
    # Future: "description", "category", "image_url"
}

# Set ONCE on product creation, never overwritten by sync
SET_ONCE_FIELDS = {
    "sku",  # Set from Shopify on import, merchant owns after that
}

# NEVER touched by sync — owned by ActualPrice systems or merchant config
SSP_OWNED_FIELDS = {
    "current_price",  # Owned by pricing engine (a product without a price takes its first, BUG-643)
    "min_price",  # Merchant guardrail
    "max_price",  # Merchant guardrail
    "cost",  # Merchant input; an empty one is filled after the sync (store_costs.py, BUG-1171)
    "sentiment_multiplier",  # Merchant/system config
    "auto_pricing_enabled",  # Merchant preference
    "keywords",  # Merchant/system config
    "is_active",  # Merchant control
}


def utc_now() -> datetime:
    """Return current UTC time as naive datetime."""
    return datetime.now(UTC)


# sync_all_products: at most this many pages of 100 products (200,000 products) in one run.
MAX_SYNC_PAGES = 2_000

# A full sync unlinks the links whose store item it did not see, unless that is more than
# this many links AND more than half of the active ones, or so many of the linked products:
# then the fetch is far more likely incomplete (a scope, a filter, a store answering in
# part) than the store emptied.
MASS_UNLINK_MIN = 10


def _are_most(missing: set, linked: set) -> bool:
    return len(missing) > MASS_UNLINK_MIN and len(missing) * 2 > len(linked)


# BUG-666: a WooCommerce store is asked about its missing products before the guard above counts them. When
# they are more than this many, beyond those the merchant has confirmed, the guard counts them first, and a
# sync it refuses has asked nothing. This many fit into one request, and a product deleted while the pages
# are read hides only one other: hundreds missing are a store that replaced its products, or a bad fetch.
ASKED_BEFORE_THE_GUARD = 100


class SyncError(Exception):
    """Base exception for sync errors. Its text is written for merchants: a sync's status shows it."""

    pass


# The SyncError of a fetch of the store's products that failed (2026-12-21): a fixed text, never
# the store client's error (ProductSyncResult.error), which the merchant would read on the card.
FETCH_FAILED_MESSAGE = "Could not fetch products from your store. Try again in a few minutes."

# The SyncError of a sync that saved no product while at least one could not be saved
# (SKIP_NOT_SAVED: a database error, not a refusal the merchant can settle). Decided 2026-12-21
# (sync-b): such a sync has failed; it ended "idle" with 0 products. sync_tasks' chord body
# applies the same rule to the chunks' totals.
NOTHING_SAVED_MESSAGE = (
    "None of your store's products could be saved. Try again; contact support if it keeps happening."
)

# The store clients' errors for a fetch that only a reconnect mends, with the code the log gives
# each: the store refused the credentials (HTTP 401: "Unauthorized" in the error maps of
# shopify_products.fetch_products and woocommerce_service.fetch_products), or the saved
# WooCommerce keys cannot be read. sync_all_products raises CredentialsInvalidError for them.
_RECONNECT_FETCH_ERRORS = {
    "Unauthorized": "unauthorized",
    ERROR_CREDENTIALS_UNREADABLE: "credentials_unreadable",
}
# Other client errors the log names by a code (both clients' texts); any other text is
# "store_client_error", and an "HTTP <status>" one "http_<status>".
_FETCH_ERROR_CODES = {
    "Rate limited": "rate_limited",
    "Service temporarily unavailable": "circuit_open",
}
_HTTP_STATUS_ERROR = re.compile(r"HTTP (\d{3})")


def _fetch_error_code(error: object) -> str:
    """A code for a store client's failed fetch (ProductSyncResult.error), for the log: never its text."""
    if not isinstance(error, str) or not error:
        return "no_error_text"
    code = _RECONNECT_FETCH_ERRORS.get(error) or _FETCH_ERROR_CODES.get(error)
    if code:
        return code
    status = _HTTP_STATUS_ERROR.fullmatch(error)
    return f"http_{status.group(1)}" if status else "store_client_error"


# Why a store product was skipped (ProductSkippedError.reason, the keys of ProductSyncHandler.skipped)
SKIP_SKU_TAKEN = "sku_taken"
SKIP_GENERATED_SKU_TAKEN = "generated_sku_taken"
SKIP_DUPLICATE_SKU_IN_STORE = "duplicate_sku_in_store"
SKIP_SKU_LINKED_TO_ANOTHER_STORE = "sku_linked_to_another_store"
SKIP_UNLINKED_BY_MERCHANT = "unlinked_by_merchant"
SKIP_NOT_SAVED = "not_saved"

# What a sync's log says of each (describe_skips): fixed texts, no exception's text
SKIP_REASONS = {
    SKIP_SKU_TAKEN: (
        "SKU already used by another product of yours, perhaps with other capitals or with spaces around it "
        "(link the two by hand, or relink the store's products)"
    ),
    SKIP_GENERATED_SKU_TAKEN: (
        "no SKU in the store, and the SKU made for it is already used by another product of yours "
        "(give the item a SKU in the store)"
    ),
    SKIP_DUPLICATE_SKU_IN_STORE: "SKU also used by another item of the store",
    SKIP_SKU_LINKED_TO_ANOTHER_STORE: "SKU already used by a product of yours that is linked to another store",
    SKIP_UNLINKED_BY_MERCHANT: (
        "unlinked or deleted by you, in whole or in part (link it again by hand, or relink the store's products)"
    ),
    SKIP_NOT_SAVED: "could not be saved",
}


def _plain(sku: str | None) -> str:
    """In small letters and without spaces around it, as lower(trim()) has it in the database."""
    return str(sku or "").strip(" ").lower()  # str(): an odd one must not fail the others of its page


def _can_be_stored(text: str) -> bool:
    """PostgreSQL takes neither a NUL nor half of a surrogate pair, and refuses the whole query for it."""
    return "\0" not in text and text == text.encode("utf-8", "replace").decode()


def written_in_two_ways(skus: Iterable[str]) -> list[str]:
    """Those of a store's SKUs that differ only in capitals, or in spaces around them: "MUG-1" and "mug-1"."""
    ways: dict[str, set[str]] = {}
    for sku in skus:
        ways.setdefault(_plain(sku), set()).add(sku)
    return sorted(sku for same in ways.values() if len(same) > 1 for sku in same)


class ProductSkippedError(SyncError):
    """One store product is not stored; the sync goes on without it.

    `reason` is one of the SKIP_* codes. The message (for the server's log) names the SKU and
    the products involved.
    """

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


class StoredMeanwhileError(ProductSkippedError):
    """
    A webhook, another sync or "Link again" has just stored the item: no link of it was found a moment ago, and now
    the product with its SKU has one. The next try finds it (BUG-680).
    """


class _OnlyAGuessError(Exception):
    """A sync can only guess which product a store item belongs to: it is stored after the others."""


def describe_skips(skipped: Mapping[str, int]) -> str | None:
    """What a sync's log says of the store products it skipped: their number, by reason; None for none.

    `skipped` maps SKIP_* codes to counts (ProductSyncHandler.skipped, or chunk results summed).
    """
    counts = {reason: count for reason, count in skipped.items() if count}
    if not counts:
        return None
    total = sum(counts.values())
    by_reason = "; ".join(
        f"{SKIP_REASONS.get(reason, SKIP_REASONS[SKIP_NOT_SAVED])}: {count}"
        for reason, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    )
    return f"Skipped {total} store product{'' if total == 1 else 's'}. {by_reason}."


class ProductSyncHandler:
    """
    Handles product synchronization business logic.

    Responsibilities:
    - Fetch products from external platforms
    - Upsert products with one link per variant
    - Handle sibling variants (multiple variants → same Product)
    - Track sync progress with cursors
    - Respect field ownership (see PLATFORM_OWNED_FIELDS, SSP_OWNED_FIELDS)

    Uses repository pattern for all database operations.

    adopt_by_sku (2026-12-11): link a store item to the merchant's existing product with the
    same store SKU (2026-12-21: or, for a Shopify item without one, with the SKU an earlier
    sync made from its id). Only for a sync the merchant started to relink the store's
    products; a routine sync skips such items (ProductSkippedError) and counts them in
    `skipped`, by reason (SKIP_* codes), for as long as the handler lives.

    updates_base_price (2026-12-23): False leaves the base_price of a product that has a price as
    it is. For a webhook: the store sends one after each price push of the app's own too.

    links_replacements (BUG-574): a store item is linked to the merchant's product with its SKU when
    that product has lost its item (_has_lost_its_item). Only once the merchant has confirmed that
    products are gone from the store.

    twin_skus (BUG-676): for a chunk, the SKUs the store has written in two ways, "MUG-1" and "mug-1"
    (written_in_two_ways). The merchant's product with one of them is that of the item with the very SKU,
    which the chunk may not see: no other item gets it. A handler that reads the whole store needs no such list.
    """

    # Service instances (cached at class level)
    _services: dict[EcommercePlatform, EcommerceService] = {}

    def __init__(
        self,
        db: AsyncSession,
        product_repo: ProductRepository,
        link_repo: LinkRepository,
        *,
        adopt_by_sku: bool = False,
        updates_base_price: bool = True,
        links_replacements: bool = False,
        twin_skus: Iterable[str] = (),
    ):
        self.db = db
        self.product_repo = product_repo
        self.link_repo = link_repo
        self.adopt_by_sku = adopt_by_sku
        self.updates_base_price = updates_base_price
        self.links_replacements = links_replacements
        self.twin_skus = frozenset(twin_skus)
        self.skipped: Counter[str] = Counter()
        # The store ids of the products skipped (upsert_products), for sync_all_products' unlinking
        self.skipped_store_ids: set[str | None] = set()
        # The products skipped, with the reason: kept only by a sync with confirm_missing
        self._refused: list[tuple[ExternalProduct, str]] | None = None
        # The items the merchant unlinked (BUG-575): read when an item without a link is met
        self._unlinked_items: list[UnlinkedItem] | None = None
        self._unlinked_ids: set[str] = set()  # the store products counted for it in `skipped`
        # What is stored after the other items (_OnlyAGuessError); None: it is stored at once
        self._guesses: list[ExternalProduct] | None = None
        # The stored form of the token or keys sync_all_products uses, once it has them: what a refusal is
        # about. The row can hold others later on: note_store_currency reads it again, and the merchant may
        # have reconnected the store meanwhile.
        self.stored_token = b""
        self._reads_whole_store = False  # not a chunk
        # The products stored together (upsert_products), and which of their SKUs the merchant's products
        # have (_is_in_use): read when the first new one is met
        self._page: list[ExternalProduct] | None = None
        self._skus_in_use: set[str] | None = None

    @classmethod
    def get_service(cls, platform: EcommercePlatform) -> EcommerceService:
        """Get the appropriate e-commerce service (cached)."""
        if platform not in cls._services:
            if platform == EcommercePlatform.SHOPIFY:
                cls._services[platform] = ShopifyService()
            elif platform == EcommercePlatform.WOOCOMMERCE:
                cls._services[platform] = WooCommerceService()
            else:
                raise ValueError(f"Unsupported platform: {platform}")
        return cls._services[platform]

    # ─── Main sync orchestration ─────────────────────────────────

    async def sync_all_products(
        self,
        integration: Integration,
        sync_type: str,
        *,
        confirm_missing: int | None = None,
    ) -> tuple[int, int, int]:
        """
        Sync all products from external platform.

        Used by:
        - WooCommerce (always single-pass)
        - Small Shopify stores (≤ 1 page / ≤ CHUNK_SIZE products)

        For large Shopify stores the parallel chunk path in sync_tasks.py
        calls fetch_product_cursors() + upsert_products() instead.

        Commits are batched per page (100 products) for performance.
        Tracks (external_product_id, external_variant_id) tuples for
        accurate deletion detection of individual variants.

        Each product runs in a SAVEPOINT of its own (upsert_products, 2026-12-11): a product
        that fails is skipped and counted in `skipped`, and the sync goes on. A skipped
        product counts as seen: the links of the items the store returned are not unlinked,
        a link of a product without variants in the migrated (X, X) form included
        (2026-12-14). The soft time limit is not a product's error: it ends the sync.

        Every answer of the store takes a reconnect back that was asked for before it
        (take_back_an_earlier_reconnect): it stayed after a page that failed later on.

        Args:
            integration: The integration to sync
            sync_type: "full" or "incremental"
            confirm_missing: how many linked store items the merchant has said are gone (the
                number the refused sync named; each variant of a product is one). A full sync then unlinks up to that many,
                even when they are most of the store (see MASS_UNLINK_MIN), and links the
                store's items with their SKUs in their place (BUG-574). When it does not come
                to that, the next full sync does it (replaced_products).

        Returns:
            Tuple of (created, updated, deleted) counts

        Raises:
            SyncError: the fetch failed (FETCH_FAILED_MESSAGE, 2026-12-21), a WooCommerce store's
                answer about its missing products (BUG-666) included; the store answered
                a page with no product this run had not seen yet; it still had more after
                MAX_SYNC_PAGES pages; no product could be saved while at least one could not
                (NOTHING_SAVED_MESSAGE, 2026-12-21; `skipped` says how many); or a full sync
                would unlink most of the store. Pages already stored stay committed, without the
                items kept for after the last page (_OnlyAGuessError); nothing is unlinked.
            CredentialsInvalidError: the stored token cannot be decrypted (2026-12-14), or
                Shopify refused to refresh it (get_access_token): the merchant has to
                reconnect. Nothing is fetched or unlinked. Also (2026-12-21) when the store
                refused the credentials of a fetch, or the saved WooCommerce keys cannot be
                read (_raise_fetch_failure); pages already stored stay committed.
        """
        service = self.get_service(integration.platform)
        # credential_reader: no token stored, or one this ENCRYPTION_KEY cannot decrypt (Bug
        # 313.01), is CredentialsInvalidError. Only a reconnect helps, as for a token the store
        # refuses. Another ValueError (a store URL that is no shop) says nothing about the token.
        access_token = await get_access_token(
            self.db, integration, decrypt=credential_reader(integration, decrypt_token)
        )
        self.stored_token = integration.access_token_encrypted  # a pair refreshed just now included

        created, updated, deleted = 0, 0, 0
        began = utc_now()
        seen_link_keys: set = set()
        lacking_variants: set[str] = set()
        totals: set[int | None] = set()  # how many products the store said it has, with each page
        self._refused = None if confirm_missing is None else []
        if sync_type == "full" and await is_replacing_products(self.db, integration.id):
            self.links_replacements = True

        cursor = integration.sync_cursor if sync_type == "incremental" else None
        currency = await self._ask_for_the_currency(service, integration, access_token)
        if currency_code(currency):
            await take_back_an_earlier_reconnect(self.db, integration.id, self.stored_token)

        pages = 0
        has_more = True
        self._guesses = [] if self.adopt_by_sku or self.links_replacements else None  # for after the last page
        self._reads_whole_store = True
        while has_more:
            result = await service.fetch_products(
                store_url=integration.store_url,
                access_token=access_token,
                cursor=cursor,
                limit=100,
            )

            if not result.success:
                self._raise_fetch_failure(integration, result.error)
            await take_back_an_earlier_reconnect(self.db, integration.id, self.stored_token)

            page_keys = self._link_keys(result.products)
            if page_keys and page_keys <= seen_link_keys:
                # A cursor the store did not advance: the same page again, and again.
                raise SyncError(
                    f"The store returned the same products again after {pages} pages; "
                    "paging stopped. Nothing was unlinked."
                )
            seen_link_keys |= page_keys
            totals.add(result.total)
            lacking_variants |= {p.id for p in result.products if self._may_lack_variants(integration, p)}

            c, u = await self._store_fetched(integration, result.products, currency)
            created += c
            updated += u

            cursor = result.next_cursor
            has_more = result.has_more
            pages += 1

            # Single commit per page — covers the cursor and every upsert above
            integration.sync_cursor = cursor
            self.db.add(integration)
            await self.db.commit()

            if has_more and pages >= MAX_SYNC_PAGES:
                raise SyncError(
                    f"Stopped after {MAX_SYNC_PAGES} pages ({MAX_SYNC_PAGES * 100} products) "
                    "and the store still reports more. Nothing was unlinked."
                )

        guesses, self._guesses = self._guesses or [], None
        for start in range(0, len(guesses), 100):  # a commit for each 100, as for a page
            c, u, _ = await self.upsert_products(integration, guesses[start : start + 100])
            created += c
            updated += u
            await self.db.commit()

        # Decided 2026-12-21 (sync-b): no product saved while at least one could not be saved
        # is a failed sync, not an "idle" one with 0 products. Before the unlinking, which
        # commits: a sync that saved nothing unlinks nothing.
        if created + updated == 0 and self.skipped[SKIP_NOT_SAVED]:
            raise SyncError(NOTHING_SAVED_MESSAGE)

        # Handle deletions (only for full sync)
        if sync_type == "full":
            if seen_link_keys:
                if integration.platform == EcommercePlatform.WOOCOMMERCE:
                    still_there = await self._ask_about_missing(
                        service, integration, access_token, seen_link_keys, began, confirm_missing
                    )
                    seen_link_keys |= self._link_keys(still_there)
                    for start in range(0, len(still_there), 100):  # a commit for each 100, as for a page
                        c, u = await self._store_fetched(integration, still_there[start : start + 100], currency)
                        created += c
                        updated += u
                        await self.db.commit()
                    if created + updated == 0 and self.skipped[SKIP_NOT_SAVED]:
                        raise SyncError(NOTHING_SAVED_MESSAGE)  # the rule above, for these too
                # Not missing either: what a webhook or a price push wrote while the sync ran, and
                # the variants an answer may lack
                seen_link_keys |= await self.link_repo.keys_touched_since(integration.id, began)
                if lacking_variants:
                    seen_link_keys |= {
                        (link.external_product_id, link.external_variant_id)
                        for link in await self.link_repo.find_active_of_products(integration.id, lacking_variants)
                    }
                await self._refuse_mass_unlink(integration, seen_link_keys, confirm_missing)
                if confirm_missing is not None:
                    # The time limit can come between the unlinking and the storing below
                    await note_replacing_products(self.db, integration.id, True)
                    await self.db.commit()
                # A skipped product keeps a link in the migrated (X, X) form: the link that replaces
                # it was rolled back with it (2026-12-14). The links of products the sync stored
                # are compared with the store's keys as before.
                kept_migrated = {(store_id, store_id) for store_id in self.skipped_store_ids}
                deleted = await self.link_repo.disable_missing(
                    integration.id,
                    seen_link_keys | kept_migrated,
                )
                # If nothing was unlinked, one refused for a product without a link would only be refused again
                again = [kept for kept in self._refused or [] if deleted or kept[1] != SKIP_SKU_TAKEN]
                if again:
                    c, u = await self._store_replacements(integration, again)
                    created += c
                    updated += u
                # A new item can be on none of the pages too (BUG-666). It has no link the store could be asked
                # about, and only a sync that links replacements links it: the note stays for the next one.
                may_lack_items = self.skipped[SKIP_NOT_SAVED] or len(totals) > 1
                if (self.links_replacements or confirm_missing is not None) and not may_lack_items:
                    await note_replacing_products(self.db, integration.id, False)
                    await self.db.commit()
                if self.adopt_by_sku and not may_lack_items:
                    in_store = {item_id for item_id, _ in seen_link_keys}
                    await forget_items(self.db, integration.id, lambda item: item.external_product_id not in in_store)
                    await self.db.commit()
            else:
                # A full fetch that returns nothing is far more likely a bad fetch (wrong
                # shop, scope, query) than a store that deleted everything. Disabling every
                # link on that evidence makes all products show as "not found", so fail the
                # sync instead: the same rule as SyncService.run_sync (dae210e).
                linked = await self.link_repo.count_active(integration.id)
                if linked > 0:
                    raise SyncError(
                        f"The store returned no products, but {linked} store items (each variant of a product is one) "
                        "are linked. Nothing was unlinked. Check the store connection and try again."
                    )

        return created, updated, deleted

    @staticmethod
    def _link_keys(external_products: Collection[ExternalProduct]) -> set[tuple[str, str | None]]:
        """The keys of the links these store products have: (product id, variant id, None without variants)."""
        return {
            (external_product.id, variant.id if variant else None)
            for external_product in external_products
            for variant in (external_product.variants or [None])
        }

    async def _store_fetched(
        self, integration: Integration, external_products: list[ExternalProduct], currency: str | None
    ) -> tuple[int, int]:
        """Store what sync_all_products fetched, and return (created, updated). Does not commit."""
        for external_product in external_products:
            external_product.currency = external_product.currency or currency

        # One SAVEPOINT per product (OQ4, 2026-12-11): one product's error, a database
        # error included, no longer fails the whole sync.
        created, updated, _ = await self.upsert_products(integration, external_products)
        return created, updated

    async def _ask_about_missing(
        self,
        service: WooCommerceService,
        integration: Integration,
        access_token: str,
        seen_link_keys: set,
        began: datetime,
        confirm_missing: int | None,
    ) -> list[ExternalProduct]:
        """
        The linked products a WooCommerce store still has although none of its pages did (BUG-666): one
        moves to a page that was read already when another is deleted meanwhile. The store is asked for
        the missing ones by their ids, and not at all when none is missing.

        `seen_link_keys`: of what the pages had. A product they had is not asked about when a variant of it
        is missing: the store has answered that.

        Raises as for a page when the store does not answer, and the guard's SyncError when so many are
        missing that asking first would be for nothing (ASKED_BEFORE_THE_GUARD).
        """
        touched = await self.link_repo.keys_touched_since(integration.id, began)
        missing, linked = await self._missing_items(integration, seen_link_keys | touched)
        product_ids = sorted({item[0] for item in missing} - {key[0] for key in seen_link_keys})
        if not product_ids:
            return []
        if len(product_ids) - (confirm_missing or 0) > ASKED_BEFORE_THE_GUARD:
            self._refuse_too_many(missing, linked, confirm_missing)

        await self.db.commit()  # as between two pages: no transaction stays open while the store answers
        answer = await service.fetch_products_by_id(integration.store_url, access_token, product_ids)
        if not answer.success:
            self._raise_fetch_failure(integration, answer.error)
        await take_back_an_earlier_reconnect(self.db, integration.id, self.stored_token)
        return answer.products

    @staticmethod
    async def _ask_for_the_currency(
        service: EcommerceService, integration: Integration, access_token: str
    ) -> str | None:
        """What a store that does not say its currency with its products answers; it is no reason not to sync."""
        try:
            return await service.fetch_currency(integration.store_url, access_token)
        except SoftTimeLimitExceeded:
            raise  # the task's time is up
        except Exception as exc:
            logger.warning(
                "The store of integration %s did not say its currency (%s)", integration.id, type(exc).__name__
            )
            return None

    @staticmethod
    def _raise_fetch_failure(integration: Integration, error: object) -> NoReturn:
        """End the sync for a fetch of the store's products that failed (2026-12-21).

        `error` is the store client's ProductSyncResult.error. When only a reconnect mends it
        (the store refused the credentials: HTTP 401; WooCommerce keys that cannot be read),
        CredentialsInvalidError, which the sync task records as the reconnect state (status
        ERROR, CREDENTIALS_INVALID_RECONNECT_REQUIRED) as it does for a token that cannot be
        decrypted. Otherwise SyncError(FETCH_FAILED_MESSAGE): the SyncError's text becomes the
        integration's error_message, which the store's card shows, so it does not carry the
        client's text. The log names the failure by a code only (_fetch_error_code).

        One rule for every fetch of a sync: sync_all_products, and the chunk tasks of a chord
        (sync_tasks._sync_chunk, 2026-12-23), which retry the SyncError.
        """
        code = _fetch_error_code(error)
        logger.warning(
            "product sync: fetching the products of integration %s failed (%s)",
            integration.id,
            code,
        )
        if code in _RECONNECT_FETCH_ERRORS.values():
            raise CredentialsInvalidError(
                store_url=integration.store_url,
                integration_id=str(integration.id),
                detail=f"the products could not be fetched with the stored credentials ({code})",
            )
        raise SyncError(FETCH_FAILED_MESSAGE)

    async def _refuse_mass_unlink(
        self, integration: Integration, seen_link_keys: set, confirm_missing: int | None = None
    ) -> None:
        """Raise SyncError, unlinking nothing, when a full sync would unlink most of the store.

        The same rule as for a fetch that returns nothing at all (above): a fetch that is
        missing most of the linked products is far more likely incomplete than a store
        that deleted them. A few at a time, or a minority, are unlinked as before.

        A link in the form migration cbc9741ade41 gave WooCommerce links (variant id = product
        id) counts as seen when the store returned that product without variants, the key
        (X, None) the sync gives it (missed-2, 2026-12-11): the store has it. It used to count
        as missing, and with a few products really deleted the guard refused every full sync
        of such a store. disable_missing still disables those links: the sync links the
        product in its own form, (X, None).

        The guard counts store items, not links (2026-12-14): by now a product found in the
        store has its (X, None) link next to its (X, X) one, and counting both made the
        guard compare the missing items with up to twice the store's size.

        So does such a link of a Shopify product (2026-12-23), whose variants the sync links on their
        own: the store returned them.
        """
        missing, linked = await self._missing_items(integration, seen_link_keys)
        self._refuse_too_many(missing, linked, confirm_missing)

    async def _missing_items(self, integration: Integration, seen_link_keys: set) -> tuple[set, set]:
        """The linked store items (_item_key) that are not in `seen_link_keys`, and all the linked ones."""
        active = await self.link_repo.find_active_by_integration(integration.id)
        seen_items = {key[0]: key for key in seen_link_keys}
        items = {self._item_key(link, seen_link_keys, seen_items) for link in active}
        return items - seen_link_keys, items

    @staticmethod
    def _refuse_too_many(missing: set[tuple], linked: set[tuple], confirm_missing: int | None) -> None:
        """
        Raise SyncError when the `missing` ones of the `linked` items are too many to unlink without the
        merchant's word: most of the items, or most of the products with all their items (2026-12-24: one
        product can have 2,048 variants, more than hundreds of products with one). An item begins with the
        id of its store product.
        """
        if confirm_missing is not None and len(missing) <= confirm_missing:
            return
        products = {item[0] for item in linked}
        gone = products - {item[0] for item in linked - missing}
        if _are_most(missing, linked) or _are_most(gone, products):
            raise SyncError(
                f"{len(missing)} of the {len(linked)} linked store items (each variant of a product is one) "
                "were not in what the store returned. Nothing was unlinked: that many at once is more likely an incomplete fetch than "
                "products deleted from the store. Check the store connection and try again."
            )

    async def unlink_gone(
        self,
        integration_id: UUID,
        product_ids: Collection[str],
        link_ids: Collection[str],
        *,
        since: datetime | None,
        confirm_missing: int | None = None,
    ) -> int:
        """
        The end of a chunked Shopify sync (BUG-655): turn off the active links of the products the store
        no longer lists (`product_ids`) and of the variants its products no longer have (`link_ids`, from
        links_of_missing_variants), and return their number. Commits.

        The one-pass sync's rules: SyncError, turning off nothing, when they are most of the store's
        links; a link written since the sync began (`since`) is not missing; and one in the form
        migration cbc9741ade41 gave it (variant id = product id) is turned off, but not counted, once
        its product's variants have links of their own (_item_key).

        Products it turns off on the merchant's word (confirm_missing) are noted as still to be replaced by
        the store's new items (replaced_products).
        """
        active = await self.link_repo.find_active_by_integration(integration_id)
        touched = await self.link_repo.keys_touched_since(integration_id, since) if since else set()
        gone = [
            link
            for link in active
            if (link.external_product_id in product_ids or str(link.id) in link_ids)
            and (link.external_product_id, link.external_variant_id) not in touched
        ]
        replaced = {
            link.id
            for link in gone
            if link.external_variant_id == link.external_product_id and str(link.id) in link_ids
        }
        missing, linked = (
            {(link.external_product_id, link.id) for link in links if link.id not in replaced}
            for links in (gone, active)
        )
        self._refuse_too_many(missing, linked, confirm_missing)
        self.link_repo.turn_off(gone)
        if gone and product_ids and confirm_missing is not None:
            await self.db.flush()
            await note_replacing_products(self.db, integration_id, True)
        await self.db.commit()
        return len(gone)

    @staticmethod
    def _may_lack_variants(integration: Integration, external_product: ExternalProduct) -> bool:
        """True for a Shopify product not known to have all its variants here, or without any: every product there has one."""
        all_here = bool(external_product.variants) and external_product.variants_complete
        return integration.platform == EcommercePlatform.SHOPIFY and not all_here

    async def links_of_missing_variants(
        self, integration: Integration, external_products: Collection[ExternalProduct]
    ) -> list[ProductIntegrationLink]:
        """
        The active links of these store products to a variant their answer no longer has: a price push
        goes to every active link of a product, and fails when one of them does. For a WooCommerce
        product without variants that is a link in the form migration cbc9741ade41 gave it (variant id =
        product id), once it has its new one: a product upsert_products skipped keeps it. None for an
        answer that may lack variants.
        """
        present: dict[str, set[str | None]] = {
            product.id: {variant.id for variant in product.variants or []} or {None}
            for product in external_products
            if not self._may_lack_variants(integration, product)
        }
        if not present:
            return []
        for store_id in self.skipped_store_ids & present.keys():
            present[store_id].add(store_id)
        links = await self.link_repo.find_active_of_products(integration.id, present.keys())
        return [link for link in links if link.external_variant_id not in present[link.external_product_id]]

    async def _store_replacements(
        self, integration: Integration, refused: list[tuple[ExternalProduct, str]]
    ) -> tuple[int, int]:
        """
        After the merchant's word that products are gone (BUG-574): store the products this sync refused
        once more. One whose SKU belonged to a product that is unlinked now takes its item's place. One
        with nearly the SKU of a product that is still linked gets a product of its own.
        """
        self._refused = None
        self.skipped -= Counter(reason for _, reason in refused)
        self.skipped_store_ids -= {external_product.id for external_product, _ in refused}
        self.links_replacements = True
        created, updated, _ = await self.upsert_products(integration, [product for product, _ in refused])
        await self.db.commit()
        return created, updated

    @staticmethod
    def _item_key(link, seen_link_keys: set, seen_items: dict) -> tuple:
        """The store item `link` is for, keyed as the sync keys the store's items.

        Its own key, except a link in the migrated (X, X) form, which is for the product X: the
        key the store returned it by (`seen_items`), else (X, None). Unless the store did return
        a variant X of product X.
        """
        key = (link.external_product_id, link.external_variant_id)
        if key not in seen_link_keys and link.external_variant_id == link.external_product_id:
            return seen_items.get(link.external_product_id, (link.external_product_id, None))
        return key

    async def upsert_products(
        self,
        integration: Integration,
        external_products: list[ExternalProduct],
    ) -> tuple[int, int, int]:
        """
        Upsert a pre-fetched list of ExternalProduct objects into the local DB.

        Called by sync_tasks.sync_integration_products_chunk after it has
        already fetched one page from Shopify via fetch_products(cursor=cursor).

        The chunk task owns pagination; this method owns DB upsert logic.
        Deletion is NOT performed here — deletions only run at the end of a
        full sync once all chunks have completed (unlink_gone, which
        sync_integration_products_complete calls).

        Does NOT commit — the chunk task commits once after this returns.

        Each product runs in a SAVEPOINT of its own (2026-12-11, BUG-324): when one fails,
        a database error included (a failed flush), only its own changes are rolled back
        and the session stays usable for the rest of the chunk and the commit. A product
        skipped is counted in `skipped` by its reason: the ProductSkippedError's, or
        SKIP_NOT_SAVED for any other error (2026-12-11, round 2b), and its store id kept in
        `skipped_store_ids`. Celery's soft time limit is not a product's error: it is raised on,
        after the product's SAVEPOINT is rolled back, and ends the sync, or the chunk, which its task
        retries (2026-12-14). Since 2026-12-24 it comes as a cancellation at an `await` (run_async),
        no longer as SoftTimeLimitExceeded, an Exception, in any line.

        Args:
            integration:       The integration being synced.
            external_products: Pre-fetched list of ExternalProduct from one page.

        Returns:
            Tuple of (created, updated, deleted) — deleted is always 0 here
            because partial-chunk deletion would be incorrect.
        """
        self._unlinked_items = None  # read again for each page: a merchant can unlink while a sync runs
        self._page, self._skus_in_use = external_products, None
        if (self.adopt_by_sku or self.links_replacements) and self._guesses is None:
            # A chunk: its page is all it has
            self._guesses = []
            created, updated = await self._upsert_each(integration, external_products)
            guesses, self._guesses = self._guesses, None
            c, u = await self._upsert_each(integration, guesses)
            created, updated = created + c, updated + u
        else:
            created, updated = await self._upsert_each(integration, external_products)
        self._page = None

        # The rest after the links: it locks the store's row.
        if self.adopt_by_sku:
            keys = self._link_keys(external_products)
            complete = {p.id for p in external_products if p.variants and not self._may_lack_variants(integration, p)}
            # One that is stored later, or was left out, keeps its notes: they say which product is its own
            complete -= {p.id for p in self._guesses or []} | self.skipped_store_ids
            await forget_items(
                self.db,
                integration.id,
                lambda item: (
                    item.external_product_id in complete
                    and item.external_variant_id is not None
                    and item[:2] not in keys
                ),
            )
        # The currency of the store's prices (BUG-625)
        codes = {currency_code(getattr(product, "currency", None)) for product in external_products} - {None}
        if codes:
            await note_store_currency(self.db, integration.id, codes.pop())

        return created, updated, 0

    async def _upsert_each(self, integration: Integration, external_products: list[ExternalProduct]) -> tuple[int, int]:
        """upsert_products' work on each product: (created, updated)."""
        guesses = self._guesses if self._guesses is not None else []
        created = 0
        updated = 0
        for external_product in external_products:
            try:
                try:
                    c, u = await self._upsert_alone(integration, external_product)
                except (IntegrityError, StoredMeanwhileError):
                    # A webhook or another sync has stored the item since it was looked for here, or may have.
                    # Now it is found (BUG-680).
                    c, u = await self._upsert_alone(integration, external_product)
                created += c
                updated += u
            except _OnlyAGuessError:
                guesses.append(external_product)
            except ProductSkippedError as skipped:
                self.skipped[skipped.reason] += 1
                self.skipped_store_ids.add(getattr(external_product, "id", None))
                if self._refused is not None:
                    self._refused.append((external_product, skipped.reason))
                logger.warning(
                    "upsert_products: skipped store product %s (%s): %s",
                    getattr(external_product, "id", "unknown"),
                    skipped.reason,
                    skipped,
                )
            except SoftTimeLimitExceeded:
                raise  # the task's time is up: not this product's error (see above)
            except Exception as exc:
                # Log and continue — one bad product should not abort the chunk.
                # The chunk task's retry logic handles transient failures at
                # the Shopify API level; individual product failures are logged
                # and skipped to maximise sync coverage.
                self.skipped[SKIP_NOT_SAVED] += 1
                self.skipped_store_ids.add(getattr(external_product, "id", None))
                logger.error(
                    "upsert_products: skipped product %s: %s",
                    getattr(external_product, "id", "unknown"),
                    type(exc).__name__,
                )
        return created, updated

    async def _upsert_alone(self, integration: Integration, external_product: ExternalProduct) -> tuple[int, int]:
        """upsert_product in a SAVEPOINT of its own."""
        async with self.db.begin_nested():
            return await self.upsert_product(integration, external_product)

    # ─── Product upsert logic ────────────────────────────────────

    async def upsert_product(
        self,
        integration: Integration,
        external_product: ExternalProduct,
    ) -> tuple[int, int]:
        """
        Create or update product variant links from external data.

        One link per variant, not one per product.
        Does NOT commit — caller batches commits per page.

        Returns:
            Tuple of (created, updated) counts
        """
        created, updated = 0, 0

        variants = external_product.variants or []
        if not variants:
            existing_link = await self.link_repo.find_by_external_id(
                integration.id,
                external_product.id,
                external_variant_id=None,
            )
            if existing_link:
                return await self._update_existing(
                    existing_link,
                    external_product,
                    variant_price=external_product.price,
                    variant_compare_at_price=external_product.compare_at_price,
                )
            self._unlinked_items = None  # read after the links: a product deleted just now is noted
            return await self._create_or_link(
                integration,
                external_product,
                variant_id=None,
                variant_sku=external_product.sku,
                variant_price=external_product.price,
                variant_compare_at_price=external_product.compare_at_price,
            )

        # One query for all of them: a store product can have 2,048 variants (2026-12-24, BUG-656)
        known = await self.link_repo.find_by_external_product(integration.id, external_product.id)
        self._unlinked_items = None  # read after the links: a product deleted just now is noted
        if not known and await self._unlinked_variants(integration, external_product.id):
            return self._left_unlinked(external_product.id)  # as _create_or_link does for each variant
        links = [known.get(variant.id) for variant in variants]
        sibling_link = next(iter(known.values()), None)
        priced_by = self._oldest_of_each_product(links)
        # Held until all are stored: the session forgets an unchanged product nothing refers to, and
        # _update_existing asks for it once for each variant
        _products = [await self.product_repo.find_by_id(product_id) for product_id in priced_by]
        for variant, existing_link in zip(variants, links, strict=True):
            if existing_link:
                c, u = await self._update_existing(
                    existing_link,
                    external_product,
                    variant_price=variant.price,
                    variant_compare_at_price=getattr(variant, "compare_at_price", None),
                    prices_the_product=existing_link is priced_by[existing_link.product_id],
                )
            else:
                c, u = await self._create_or_link(
                    integration,
                    external_product,
                    variant_id=variant.id,
                    variant_sku=variant.sku,
                    variant_price=variant.price,
                    variant_compare_at_price=getattr(variant, "compare_at_price", None),
                    sibling_link=sibling_link,
                )
                if sibling_link is None and (c or u) and variant is not variants[-1]:
                    # The link just made: the variants after it need no look-up of their own
                    sibling_link = await self.link_repo.find_any_by_external_product(
                        integration.id, external_product.id
                    )
            created += c
            updated += u

        return created, updated

    @staticmethod
    def _oldest_of_each_product(links: list[ProductIntegrationLink | None]) -> dict[UUID, ProductIntegrationLink]:
        """
        For each product that `links` lead to, the one made first (created_at, then id). A new
        product gets the price of the variant whose link is made first, and
        PriceSyncService._get_active_link reads the store's price by the same rule. The variants of
        one store item can be linked to different products of the merchant.
        """
        oldest: dict[UUID, ProductIntegrationLink] = {}
        for link in links:
            if link is None:
                continue
            first = oldest.setdefault(link.product_id, link)
            if (link.created_at, link.id) < (first.created_at, first.id):
                oldest[link.product_id] = link
        return oldest

    async def _update_existing(
        self,
        link,
        external_product: ExternalProduct,
        variant_price: float | None = None,
        variant_compare_at_price: float | None = None,
        *,
        prices_the_product: bool = True,
    ) -> tuple[int, int]:
        """Update existing product and link respecting field ownership.

        FIELD OWNERSHIP RULES:
        - PLATFORM_OWNED_FIELDS: update from Shopify if changed
        - SET_ONCE_FIELDS: never overwrite (merchant owns after import)
        - SSP_OWNED_FIELDS: never touch

        The link gets `variant_price` and `variant_compare_at_price`: the variant's own, as
        _create_or_link gives a new link (the product's own for a product without variants).
        BUG-576 (2026-12-21): it got the product's compare-at price, which for Shopify is its
        first variant's, so every other variant's link carried that one.

        prices_the_product (BUG-641): False for the product's other variants. The product has one
        price, and `variant_price` is it only for the variant the product got it from.

        Does NOT commit — caller batches commits per page.
        """
        product = await self.product_repo.find_by_id(link.product_id)

        if not product:
            logger.warning(f"Product {link.product_id} not found for link, skipping update")
            return 0, 0

        update_kwargs = {}

        # ── PLATFORM_OWNED_FIELDS: always sync from Shopify ──
        if external_product.title and external_product.title != product.name:
            update_kwargs["name"] = external_product.title

        if prices_the_product and variant_price is not None:
            # BUG-643: stored while the store had no price for it, so this one is its first.
            first_price = variant_price > 0 and not product.current_price
            if first_price:
                update_kwargs["current_price"] = variant_price
            if variant_price != float(product.base_price) and (
                self.updates_base_price or (first_price and not product.base_price)
            ):
                update_kwargs["base_price"] = variant_price

        # ── SET_ONCE_FIELDS: only fill if empty ──
        # SKU: merchant owns it after import. Only populate if currently blank.
        if not product.sku and external_product.sku:
            update_kwargs["sku"] = external_product.sku

        # ── SSP_OWNED_FIELDS: never touched ──
        # current_price (once it has a price), min_price, max_price, cost, sentiment_multiplier,
        # auto_pricing_enabled, keywords, is_active — all untouched.

        if update_kwargs:
            await self.product_repo.update(product, **update_kwargs)

        # 303.02: a link we just saw on the platform is live again, even if an
        # earlier sync had disabled it. Persisted by the caller's commit.
        link.sync_enabled = True

        # Update link prices (platform-owned data on the link): the variant's own
        await self.link_repo.update_prices(
            link,
            external_price=variant_price,
            external_compare_at_price=variant_compare_at_price,
        )

        return 0, 1

    async def _create_or_link(
        self,
        integration: Integration,
        external_product: ExternalProduct,
        variant_id: str | None = None,
        variant_sku: str | None = None,
        variant_price: float | None = None,
        variant_compare_at_price: float | None = None,
        *,
        sibling_link: ProductIntegrationLink | None = None,
    ) -> tuple[int, int]:
        """Create new product or link new variant to existing product.

        Matches on external IDs first: a sibling variant's product. Then on the SKU, which
        uq_products_user_id_sku makes the merchant's products unique by: when a product of the
        merchant already has it, the store product is skipped (ProductSkippedError, see
        _refuse_adoption) unless this handler adopts by SKU (adopt_by_sku) and the adoption is
        allowed; an adopted product is linked through the usual link + update path (BUG-324).
        So it is with a product that has the SKU in other letters (BUG-676, _unlinked_with_a_similar_sku).
        Only when no product has the SKU is a new Product created; with adopt_by_sku, also only when
        there is no likely one (_likely_product). The store's other items come before that guess: one of
        them can have the very SKU of the product, given to it after the wrong item was unlinked. A chunk
        does not see them all, and leaves an item without a SKU to "Link again" then.

        A variant the merchant unlinked is left alone (BUG-575), and so is a new variant of an item
        without any link left: the merchant unlinked all of it.

        sibling_link: a link of the store product, when the caller knows one; else it is looked up.

        Does NOT commit — caller batches commits per page.
        """
        unlinked = await self._unlinked_variants(integration, external_product.id)
        if variant_id in unlinked:
            return self._left_unlinked(external_product.id)

        sku = variant_sku or self._generate_sku(integration.platform, external_product)
        if variant_id and not variant_sku:
            sku = f"{integration.platform.value.upper()}-{variant_id}"
        # No SKU of its own in the store: the one above was made from the store's id, which for
        # WooCommerce only identifies the item within its store (post ids repeat between sites);
        # Shopify's ids are unique across all shops (see _refuse_adoption).
        generated_sku = not variant_sku

        # Check if another variant of same product already created a Product
        sibling_link = sibling_link or await self.link_repo.find_any_by_external_product(
            integration.id,
            external_product.id,
        )

        if sibling_link:
            logger.info(
                f"Product for {external_product.id} exists (via sibling variant), adding variant link {variant_id}"
            )
            await self.link_repo.create(
                product_id=sibling_link.product_id,
                integration_id=integration.id,
                external_product_id=external_product.id,
                external_variant_id=variant_id,
                external_price=variant_price,
                external_compare_at_price=variant_compare_at_price,
                sync_enabled=True,
            )
            return 0, 1  # Count as update since product existed
        if unlinked:
            return self._left_unlinked(external_product.id)

        # The merchant may have the product already, under the same SKU (added by hand, or
        # linked to a store item that is gone): uq_products_user_id_sku allows one.
        existing = await self.product_repo.find_by_sku(integration.user_id, sku)
        if existing is None and generated_sku and variant_id and integration.platform == EcommercePlatform.SHOPIFY:
            # Or under the SKU earlier versions of the sync made for the whole item (see the top).
            item_sku = f"{integration.platform.value.upper()}-{external_product.id}"
            existing = await self.product_repo.find_by_sku(integration.user_id, item_sku)
            sku = item_sku if existing else sku
        if self.adopt_by_sku and (existing is None or generated_sku):
            likely = await self._likely_product(integration, external_product, variant_id, variant_sku)
            if likely and likely.sku and not self._made_by_a_sync(likely.sku, integration):
                if self._guesses is not None:
                    raise _OnlyAGuessError
                its_skus = {variant.sku for variant in external_product.variants or []}
                if not variant_sku and likely.sku not in its_skus and not self._reads_whole_store:
                    raise ProductSkippedError(
                        SKIP_UNLINKED_BY_MERCHANT,
                        f"store product {external_product.id} has no SKU, and product {likely.id}, which it was "
                        "unlinked from, has one: an item of another chunk can have it too",
                    )
            if likely:
                existing, generated_sku = likely, False  # not known by the SKU made for the item
        elif existing is None and variant_sku:
            existing = await self._unlinked_with_a_similar_sku(integration.user_id, variant_sku)
            if existing and self._guesses is not None:
                raise _OnlyAGuessError  # another item can have the very SKU
        if existing:
            await self._refuse_adoption(integration, external_product, existing, sku, generated_sku=generated_sku)
            logger.info(f"Linking store product {external_product.id} to existing product {existing.id}")
            link = await self.link_repo.create(
                product_id=existing.id,
                integration_id=integration.id,
                external_product_id=external_product.id,
                external_variant_id=variant_id,
                external_price=variant_price,
                external_compare_at_price=variant_compare_at_price,
                sync_enabled=True,
            )
            return await self._update_existing(
                link,
                external_product,
                variant_price=variant_price,
                variant_compare_at_price=variant_compare_at_price,
            )

        # No product exists — create Product + first variant link
        product = await self.product_repo.create(
            user_id=integration.user_id,
            name=external_product.title,
            sku=sku,
            base_price=variant_price or 0.0,
            current_price=variant_price or 0.0,
        )

        await self.link_repo.create(
            product_id=product.id,
            integration_id=integration.id,
            external_product_id=external_product.id,
            external_variant_id=variant_id,
            external_price=variant_price,
            external_compare_at_price=variant_compare_at_price,
            sync_enabled=True,
        )

        return 1, 0

    async def _unlinked_variants(self, integration: Integration, external_product_id: str) -> set[str | None]:
        """
        The variants of the store product the merchant unlinked (None: a product without variants), or
        whose product they deleted. The merchant's relink (adopt_by_sku) links them all, but for those of a
        product deleted since it started: the notes about earlier ones were taken away then
        (forget_deleted_products).
        """
        noted = {
            item
            for item in await self._items_the_merchant_unlinked(integration.id)
            if item.external_product_id == external_product_id
        }
        if noted and self.adopt_by_sku:
            noted = await of_deleted_products(self.db, noted)
        return {item.external_variant_id for item in noted}

    async def _items_the_merchant_unlinked(self, integration_id: UUID) -> list[UnlinkedItem]:
        """Read once for the products stored together (upsert_products)."""
        if self._unlinked_items is None:
            self._unlinked_items = await unlinked_store_items(self.db, integration_id)
        return self._unlinked_items

    def _left_unlinked(self, external_product_id: str) -> tuple[int, int]:
        """Nothing created, nothing updated; `skipped` counts the store product once, not each variant."""
        if external_product_id not in self._unlinked_ids:
            self._unlinked_ids.add(external_product_id)
            self.skipped[SKIP_UNLINKED_BY_MERCHANT] += 1
        return 0, 0

    async def _refuse_adoption(
        self,
        integration: Integration,
        external_product: ExternalProduct,
        existing,
        sku: str,
        *,
        generated_sku: bool,
    ) -> None:
        """Raise ProductSkippedError unless the store product may adopt `existing`, the merchant's product with its SKU.

        Decided by the owner (2026-12-11, workers-r2-1 / missed-1): a routine sync never adopts
        by SKU. The unlink routes delete the link row, so the merchant's "unlink" left nothing
        to tell such a product from one added by hand, and adopting it re-linked it: its prices
        were pushed to the store item again. Adoption is for a sync started with adopt_by_sku,
        and even then:
          * never for a SKU made from a WooCommerce store's id (generated_sku): post ids
            repeat between sites, so two stores' unrelated items share "WOOCOMMERCE-<id>";
          * never for a product with an active link to another store: its prices go there,
            and its name and base price would follow whichever store synced last.
        A product linked to another item of this store (a SKU the store has twice) is never
        adopted either. The reason names the first of these that applies, so that the sync's
        log tells the merchant what would help: a SKU in the store, or relinking the store's
        products (SKIP_SKU_TAKEN, the only case adopt_by_sku changes).

        BUG-573 (2026-12-21, decided): a SKU made from a Shopify store's id may adopt, under the
        same checks as a store SKU. Shopify's product and variant ids are unique across all
        shops, so "SHOPIFY-<variant id>", or "SHOPIFY-<product id>" from an older sync, can only
        name this store's own item, whose product an earlier sync made: after a store is
        reconnected by deleting its integration and running OAuth again (the way out of Bug
        313.01), the merchant's relink links those products again. A routine sync skips them as
        SKIP_SKU_TAKEN, whose advice (relink the store's products) is what helps there.

        BUG-574 (2026-12-23): with links_replacements, a product that has lost its item may be linked
        to the item with its SKU.

        The product is locked first (2026-12-24): a store can have a SKU twice, on two pages whose chunks
        run side by side. The second one waits here for the first one's commit, and finds its link.
        """
        if self.adopt_by_sku or self.links_replacements:
            await self.db.execute(select(Product.id).where(Product.id == existing.id).with_for_update(key_share=True))
        holder = await self.link_repo.find_active_for_product(existing.id, integration.id)
        if holder:
            this_item = holder.external_product_id == external_product.id
            raise (StoredMeanwhileError if this_item else ProductSkippedError)(
                SKIP_DUPLICATE_SKU_IN_STORE,
                f"SKU {sku!r} of store product {external_product.id} already belongs to product "
                f"{existing.id}, which is linked to store product {holder.external_product_id}",
            )
        if generated_sku and integration.platform != EcommercePlatform.SHOPIFY:
            raise ProductSkippedError(
                SKIP_GENERATED_SKU_TAKEN,
                f"store product {external_product.id} has no SKU; the SKU made for it, {sku!r}, "
                f"belongs to product {existing.id}",
            )
        elsewhere = await self._active_link_to_another_store(existing.id, integration.id)
        if elsewhere:
            raise ProductSkippedError(
                SKIP_SKU_LINKED_TO_ANOTHER_STORE,
                f"SKU {sku!r} of store product {external_product.id} belongs to product {existing.id}, "
                f"which is linked to integration {elsewhere.integration_id}",
            )
        if self.links_replacements and await self._has_lost_its_item(existing.id, integration.id):
            return
        if not self.adopt_by_sku:
            raise ProductSkippedError(
                SKIP_SKU_TAKEN,
                f"SKU {sku!r} of store product {external_product.id} belongs to product {existing.id}, "
                "which has no link to a store (a routine sync does not link by SKU)",
            )

    async def _likely_product(
        self,
        integration: Integration,
        external_product: ExternalProduct,
        variant_id: str | None,
        variant_sku: str | None,
    ) -> Product | None:
        """
        For the merchant's relink, when no product has the item's SKU: the product they unlinked the item
        from, else one with nearly the same SKU (_unlinked_with_a_similar_sku). Not the first when both have
        a SKU of their own: they are not the same then. Unless the product's is that of another variant of the
        item: a sync made the product while that variant was the first (BUG-678).
        """
        noted = await product_unlinked_from(
            self.db,
            integration,
            await self._items_the_merchant_unlinked(integration.id),
            store_item(external_product.id, variant_id),
        )
        if noted and noted.sku in self.twin_skus:
            noted = None  # the product of the item with that very SKU
        if not variant_sku:
            return noted
        its_skus = {_plain(variant.sku) for variant in external_product.variants or []} - {""}
        if noted and (not noted.sku or self._made_by_a_sync(noted.sku, integration) or _plain(noted.sku) in its_skus):
            return noted
        return await self._unlinked_with_a_similar_sku(integration.user_id, variant_sku)

    @staticmethod
    def _made_by_a_sync(sku: str, integration: Integration) -> bool:
        """From a store's id (_create_or_link), of a size the item may no longer have. No other item has it."""
        return sku.startswith(f"{integration.platform.value.upper()}-")

    async def _unlinked_with_a_similar_sku(self, user_id: UUID, sku: str) -> Product | None:
        """
        The merchant's product whose SKU differs from the store's only in upper and lower case, or in spaces
        around it. Only when there is one such product, and no store is linked to it. A push takes the two for
        the same (DUPLICATE_SKU), so the product could not be linked in any way.
        """
        if not sku.strip() or not await self._is_in_use(user_id, sku):
            return None
        linked = select(ProductIntegrationLink.id).where(
            ProductIntegrationLink.product_id == Product.id, ProductIntegrationLink.sync_enabled
        )
        stmt = (
            select(Product, linked.exists())
            .where(Product.user_id == user_id, func.lower(func.trim(Product.sku)) == func.lower(func.trim(sku)))
            .limit(2)
        )
        found = (await self.db.execute(stmt)).all()
        if len(found) != 1:
            return None
        [(product, is_linked)] = found
        if product.sku in self.twin_skus:
            return None  # the product of the item with that very SKU
        # With confirm_missing, the sync may turn that link off at its end. It stores what it refused again then.
        return None if is_linked and self._refused is None else product

    async def _is_in_use(self, user_id: UUID, sku: str) -> bool:
        """
        Whether one of the merchant's products can have this SKU, in whatever letters. One query for the
        products stored together, not one for each new item: the first import of a store makes a product for
        each of thousands. Only the first variant's SKU of an item is ever looked for.
        """
        if self._page is None:
            return True  # stored alone, for a webhook: the one query after this tells
        if self._skus_in_use is None:
            asked = {_plain(item.variants[0].sku if item.variants else item.sku) for item in self._page} - {""}
            asked = {sku for sku in asked if _can_be_stored(sku)}  # an item with another one fails alone
            plain = func.lower(func.trim(Product.sku))
            stmt = select(plain).where(Product.user_id == user_id, plain.in_(asked))
            self._skus_in_use = set((await self.db.execute(stmt)).scalars())
        return _plain(sku) in self._skus_in_use

    async def _has_lost_its_item(self, product_id: UUID, integration_id: UUID) -> bool:
        """
        True when the product is linked to the store, though by no active link (_refuse_adoption has
        looked for one): the store no longer has its item. Not so for a product added by hand, or one the
        merchant unlinked. That deletes the link, but one to another variant can be left, which the store
        dropped before: such a product is known by the note about the unlinked item, as long as nothing
        is linked to that.
        """
        stmt = select(ProductIntegrationLink.external_product_id, ProductIntegrationLink.external_variant_id).where(
            ProductIntegrationLink.product_id == product_id,
            ProductIntegrationLink.integration_id == integration_id,
        )
        linked = {store_item(*link) for link in (await self.db.execute(stmt)).tuples()}
        unlinked = await self._items_the_merchant_unlinked(integration_id)
        return bool(linked) and not any(
            item.product_id == str(product_id) and item[:2] not in linked for item in unlinked
        )

    async def _active_link_to_another_store(
        self, product_id: UUID, integration_id: UUID
    ) -> ProductIntegrationLink | None:
        """An active (sync_enabled) link of the product to an integration other than `integration_id`, if any."""
        stmt = (
            select(ProductIntegrationLink)
            .where(
                ProductIntegrationLink.product_id == product_id,
                ProductIntegrationLink.integration_id != integration_id,
                ProductIntegrationLink.sync_enabled,
            )
            .limit(1)
        )
        result = await self.db.execute(stmt)
        return result.scalars().first()

    def _generate_sku(
        self,
        platform: EcommercePlatform,
        external_product: ExternalProduct,
    ) -> str:
        """Generate SKU from external product or create a default one."""
        if external_product.sku:
            return external_product.sku
        return f"{platform.value.upper()}-{external_product.id}"
