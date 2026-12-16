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
  are more than half of the active ones (unless allow_mass_unlink=True).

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
  signal handler wherever the task's code runs): the SAVEPOINT loop counted it as a product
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
"""

import logging
from collections import Counter
from collections.abc import Mapping
from datetime import UTC, datetime
from uuid import UUID

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.encryption import decrypt_token
from models.integration import EcommercePlatform, Integration, ProductIntegrationLink
from services.integration.token_manager import get_access_token

from ..base import EcommerceService
from ..exceptions import CredentialsInvalidError
from ..repositories.link_repo import LinkRepository
from ..repositories.product_repo import ProductRepository
from ..schemas import ExternalProduct
from ..shopify_service import ShopifyService
from ..woocommerce_service import WooCommerceService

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
    "current_price",  # Owned by pricing engine
    "min_price",  # Merchant guardrail
    "max_price",  # Merchant guardrail
    "cost",  # Merchant input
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
# this many links AND more than half of the active ones: then the fetch is far more likely
# incomplete (a scope, a filter, a store answering in part) than the store emptied.
MASS_UNLINK_MIN = 10


class SyncError(Exception):
    """Base exception for sync errors. Its text is written for merchants: a sync's status shows it."""

    pass


# Why a store product was skipped (ProductSkippedError.reason, the keys of ProductSyncHandler.skipped)
SKIP_SKU_TAKEN = "sku_taken"
SKIP_GENERATED_SKU_TAKEN = "generated_sku_taken"
SKIP_DUPLICATE_SKU_IN_STORE = "duplicate_sku_in_store"
SKIP_SKU_LINKED_TO_ANOTHER_STORE = "sku_linked_to_another_store"
SKIP_NOT_SAVED = "not_saved"

# What a sync's log says of each (describe_skips): fixed texts, no exception's text
SKIP_REASONS = {
    SKIP_SKU_TAKEN: (
        "SKU already used by another product of yours (link the two by hand, or relink the store's products)"
    ),
    SKIP_GENERATED_SKU_TAKEN: (
        "no SKU in the store, and the SKU made for it is already used by another product of yours "
        "(give the item a SKU in the store)"
    ),
    SKIP_DUPLICATE_SKU_IN_STORE: "SKU also used by another item of the store",
    SKIP_SKU_LINKED_TO_ANOTHER_STORE: "SKU already used by a product of yours that is linked to another store",
    SKIP_NOT_SAVED: "could not be saved",
}


class ProductSkippedError(SyncError):
    """One store product is not stored; the sync goes on without it.

    `reason` is one of the SKIP_* codes. The message (for the server's log) names the SKU and
    the products involved.
    """

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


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
    same store SKU. Only for a sync the merchant started to relink the store's products; a
    routine sync skips such items (ProductSkippedError) and counts them in `skipped`, by
    reason (SKIP_* codes), for as long as the handler lives.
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
    ):
        self.db = db
        self.product_repo = product_repo
        self.link_repo = link_repo
        self.adopt_by_sku = adopt_by_sku
        self.skipped: Counter[str] = Counter()
        # The store ids of the products skipped (upsert_products), for sync_all_products' unlinking
        self.skipped_store_ids: set[str | None] = set()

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
        allow_mass_unlink: bool = False,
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

        Args:
            integration: The integration to sync
            sync_type: "full" or "incremental"
            allow_mass_unlink: unlink whatever a full sync did not see, even when that is
                most of the store (see MASS_UNLINK_MIN). Only for a caller that has the
                merchant's word that those products are gone.

        Returns:
            Tuple of (created, updated, deleted) counts

        Raises:
            SyncError: the fetch failed; the store answered a page with no product this run
                had not seen yet; it still had more after MAX_SYNC_PAGES pages; or a full
                sync would unlink most of the store. Pages already stored stay committed;
                nothing is unlinked.
            CredentialsInvalidError: the stored token cannot be decrypted (2026-12-14), or
                Shopify refused to refresh it (get_access_token): the merchant has to
                reconnect. Nothing is fetched or unlinked.
        """
        service = self.get_service(integration.platform)
        try:
            access_token = await get_access_token(self.db, integration, decrypt=decrypt_token)
        except ValueError as exc:
            # decrypt_token: no token stored, or one this ENCRYPTION_KEY cannot decrypt (Bug
            # 313.01). Only a reconnect helps, as for a token the store refuses.
            raise CredentialsInvalidError(
                store_url=integration.store_url,
                integration_id=str(integration.id),
                detail="the stored token cannot be decrypted",
            ) from exc

        created, updated, deleted = 0, 0, 0
        seen_link_keys: set = set()

        cursor = integration.sync_cursor if sync_type == "incremental" else None

        pages = 0
        has_more = True
        while has_more:
            result = await service.fetch_products(
                store_url=integration.store_url,
                access_token=access_token,
                cursor=cursor,
                limit=100,
            )

            if not result.success:
                raise SyncError(f"Failed to fetch products: {result.error}")

            page_keys = {
                (external_product.id, variant.id if variant else None)
                for external_product in result.products
                for variant in (external_product.variants or [None])
            }
            if page_keys and page_keys <= seen_link_keys:
                # A cursor the store did not advance: the same page again, and again.
                raise SyncError(
                    f"The store returned the same products again after {pages} pages; "
                    "paging stopped. Nothing was unlinked."
                )
            seen_link_keys |= page_keys

            # One SAVEPOINT per product (OQ4, 2026-12-11): one product's error, a database
            # error included, no longer fails the whole sync.
            c, u, _ = await self.upsert_products(integration, result.products)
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

        # Handle deletions (only for full sync)
        if sync_type == "full":
            if seen_link_keys:
                if not allow_mass_unlink:
                    await self._refuse_mass_unlink(integration, seen_link_keys)
                # A skipped product without variants keeps a link in the migrated (X, X) form:
                # its (X, None) replacement was rolled back with it (2026-12-14). The links of
                # products the sync stored are compared with the store's keys as before.
                kept_migrated = {
                    (store_id, store_id) for store_id in self.skipped_store_ids if (store_id, None) in seen_link_keys
                }
                deleted = await self.link_repo.disable_missing(
                    integration.id,
                    seen_link_keys | kept_migrated,
                )
            else:
                # A full fetch that returns nothing is far more likely a bad fetch (wrong
                # shop, scope, query) than a store that deleted everything. Disabling every
                # link on that evidence makes all products show as "not found", so fail the
                # sync instead: the same rule as SyncService.run_sync (dae210e).
                linked = await self.link_repo.count_active(integration.id)
                if linked > 0:
                    raise SyncError(
                        f"The store returned no products, but {linked} products are linked. "
                        "Nothing was unlinked. Check the store connection and try again."
                    )

        return created, updated, deleted

    async def _refuse_mass_unlink(self, integration: Integration, seen_link_keys: set) -> None:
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
        """
        active = await self.link_repo.find_active_by_integration(integration.id)
        items = {self._item_key(link, seen_link_keys) for link in active}
        missing = len(items - seen_link_keys)
        if missing > MASS_UNLINK_MIN and missing * 2 > len(items):
            raise SyncError(
                f"{missing} of the {len(items)} linked products were not in what the store returned. "
                "Nothing was unlinked: that many at once is more likely an incomplete fetch than "
                "products deleted from the store. Check the store connection and try again."
            )

    @staticmethod
    def _item_key(link, seen_link_keys: set) -> tuple:
        """The store item `link` is for, keyed as the sync keys the store's items.

        Its own key, except a link in the migrated (X, X) form, which is for the product X
        without variants: (X, None) (unless the store did return a variant X of product X).
        """
        key = (link.external_product_id, link.external_variant_id)
        if key not in seen_link_keys and link.external_variant_id == link.external_product_id:
            return (link.external_product_id, None)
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
        full sync once all chunks have completed (handled in
        sync_integration_products_complete if needed, or left for the next
        scheduled full sync).

        Does NOT commit — the chunk task commits once after this returns.

        Each product runs in a SAVEPOINT of its own (2026-12-11, BUG-324): when one fails,
        a database error included (a failed flush), only its own changes are rolled back
        and the session stays usable for the rest of the chunk and the commit. A product
        skipped is counted in `skipped` by its reason: the ProductSkippedError's, or
        SKIP_NOT_SAVED for any other error (2026-12-11, round 2b), and its store id kept in
        `skipped_store_ids`. Celery's soft time limit (SoftTimeLimitExceeded, an Exception
        raised wherever the task's code runs) is not a product's error: it is raised on, after
        the product's SAVEPOINT is rolled back, and ends the sync, or the chunk, which its task
        retries (2026-12-14).

        Args:
            integration:       The integration being synced.
            external_products: Pre-fetched list of ExternalProduct from one page.

        Returns:
            Tuple of (created, updated, deleted) — deleted is always 0 here
            because partial-chunk deletion would be incorrect.
        """
        created = 0
        updated = 0

        for external_product in external_products:
            try:
                async with self.db.begin_nested():
                    c, u = await self.upsert_product(integration, external_product)
                created += c
                updated += u
            except ProductSkippedError as skipped:
                self.skipped[skipped.reason] += 1
                self.skipped_store_ids.add(getattr(external_product, "id", None))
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
                    "upsert_products: skipped product %s: %s: %s",
                    getattr(external_product, "id", "unknown"),
                    type(exc).__name__,
                    exc,
                )

        return created, updated, 0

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
                )
            return await self._create_or_link(
                integration,
                external_product,
                variant_id=None,
                variant_sku=external_product.sku,
                variant_price=external_product.price,
                variant_compare_at_price=external_product.compare_at_price,
            )

        for variant in variants:
            existing_link = await self.link_repo.find_by_external_id(
                integration.id,
                external_product.id,
                external_variant_id=variant.id,
            )
            if existing_link:
                c, u = await self._update_existing(
                    existing_link,
                    external_product,
                    variant_price=variant.price,
                )
            else:
                c, u = await self._create_or_link(
                    integration,
                    external_product,
                    variant_id=variant.id,
                    variant_sku=variant.sku,
                    variant_price=variant.price,
                    variant_compare_at_price=getattr(variant, "compare_at_price", None),
                )
            created += c
            updated += u

        return created, updated

    async def _update_existing(
        self,
        link,
        external_product: ExternalProduct,
        variant_price: float | None = None,
    ) -> tuple[int, int]:
        """Update existing product and link respecting field ownership.

        FIELD OWNERSHIP RULES:
        - PLATFORM_OWNED_FIELDS: update from Shopify if changed
        - SET_ONCE_FIELDS: never overwrite (merchant owns after import)
        - SSP_OWNED_FIELDS: never touch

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

        if variant_price is not None and variant_price != float(product.base_price):
            update_kwargs["base_price"] = variant_price

        # ── SET_ONCE_FIELDS: only fill if empty ──
        # SKU: merchant owns it after import. Only populate if currently blank.
        if not product.sku and external_product.sku:
            update_kwargs["sku"] = external_product.sku

        # ── SSP_OWNED_FIELDS: never touched ──
        # current_price, min_price, max_price, cost, sentiment_multiplier,
        # auto_pricing_enabled, keywords, is_active — all untouched.

        if update_kwargs:
            await self.product_repo.update(product, **update_kwargs)

        # 303.02: a link we just saw on the platform is live again, even if an
        # earlier sync had disabled it. Persisted by the caller's commit.
        link.sync_enabled = True

        # Update link prices (platform-owned data on the link)
        await self.link_repo.update_prices(
            link,
            external_price=variant_price,
            external_compare_at_price=external_product.compare_at_price,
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
    ) -> tuple[int, int]:
        """Create new product or link new variant to existing product.

        Matches on external IDs first: a sibling variant's product. Then on the SKU, which
        uq_products_user_id_sku makes the merchant's products unique by: when a product of the
        merchant already has it, the store product is skipped (ProductSkippedError, see
        _refuse_adoption) unless this handler adopts by SKU (adopt_by_sku) and the adoption is
        allowed; an adopted product is linked through the usual link + update path (BUG-324).
        Only when no product has the SKU is a new Product created.

        Does NOT commit — caller batches commits per page.
        """
        sku = variant_sku or self._generate_sku(integration.platform, external_product)
        if variant_id and not variant_sku:
            sku = f"{integration.platform.value.upper()}-{variant_id}"
        # No SKU of its own in the store: the one above was made from the store's id, which
        # only identifies the item within its store (WooCommerce post ids repeat between sites).
        generated_sku = not variant_sku

        # Check if another variant of same product already created a Product
        sibling_link = await self.link_repo.find_any_by_external_product(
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

        # The merchant may have the product already, under the same SKU (added by hand, or
        # linked to a store item that is gone): uq_products_user_id_sku allows one.
        existing = await self.product_repo.find_by_sku(integration.user_id, sku)
        if existing:
            await self._refuse_adoption(integration, external_product, existing, sku, generated_sku=generated_sku)
            logger.info(f"Linking store product {external_product.id} to existing product {existing.id} by SKU")
            link = await self.link_repo.create(
                product_id=existing.id,
                integration_id=integration.id,
                external_product_id=external_product.id,
                external_variant_id=variant_id,
                external_price=variant_price,
                external_compare_at_price=variant_compare_at_price,
                sync_enabled=True,
            )
            return await self._update_existing(link, external_product, variant_price=variant_price)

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
          * never for a SKU made from the store's id (generated_sku): WooCommerce post ids
            repeat between sites, so two stores' unrelated items share "WOOCOMMERCE-<id>";
          * never for a product with an active link to another store: its prices go there,
            and its name and base price would follow whichever store synced last.
        A product linked to another item of this store (a SKU the store has twice) is never
        adopted either. The reason names the first of these that applies, so that the sync's
        log tells the merchant what would help: a SKU in the store, or relinking the store's
        products (SKIP_SKU_TAKEN, the only case adopt_by_sku changes).
        """
        holder = await self.link_repo.find_active_for_product(existing.id, integration.id)
        if holder:
            raise ProductSkippedError(
                SKIP_DUPLICATE_SKU_IN_STORE,
                f"SKU {sku!r} of store product {external_product.id} already belongs to product "
                f"{existing.id}, which is linked to store product {holder.external_product_id}",
            )
        if generated_sku:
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
        if not self.adopt_by_sku:
            raise ProductSkippedError(
                SKIP_SKU_TAKEN,
                f"SKU {sku!r} of store product {external_product.id} belongs to product {existing.id}, "
                "which has no link to a store (a routine sync does not link by SKU)",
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
