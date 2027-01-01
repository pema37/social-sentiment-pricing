"""
The store sync's handler on a real AsyncSession, after the round-2b review (2026-12-14).

  * The soft time limit (Celery's SoftTimeLimitExceeded, an Exception raised from a signal
    handler wherever the task's code is running) is not one product's error. Before round 2b
    the one-pass sync called upsert_product directly and the limit ended it; round 2b ran it
    through upsert_products' SAVEPOINT loop, which counted the limit as "could not be saved"
    (as it always had for chunks), and the one-pass sync ran on past the limit and reported
    success without that product (the hard limit could kill it 30 s later, its log left open).
    It ends the sync again, and a chunk now meets its task's retry for the soft limit.
  * The mass-unlink guard counts store items, not links. A WooCommerce product whose link is
    still in the migrated (X, X) form has two active links once the sync has linked it as
    (X, None) (disable_missing drops the old one only afterwards), so the guard compared its
    missing count with that doubled number: a migrated store refused a full sync only when
    more than two thirds of it was missing, not more than half.
  * A store product the sync skipped keeps the links of what the store returned, in either
    form: a skipped product whose link was in the migrated (X, X) form lost its only active
    link (its (X, None) replacement was rolled back with it, and disable_missing compares raw
    keys). A variant the store no longer lists is unlinked as before, skipped product or not.

The fixtures are those of tests/test_r2b_sync_store_products.py: the real handler and
repositories on SQLite in memory (aiosqlite), the store a stand-in for the platform client.
They are imported from there, so the tests' parameters of the same names are no redefinition.
"""

# ruff: noqa: F811

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import select, text

from models.integration import EcommercePlatform, ProductIntegrationLink
from tests.test_r2b_sync_store_products import (  # noqa: F401  fixtures and helpers
    a_link,
    a_product,
    a_store,
    db,
    engine,
    links_of,
    merchant,
    products_by_sku,
    shop,
    shopify_item,
    sync,
    unload_modules_imported_by_tests,
    woocommerce_item,
)


def stopped_by_the_soft_time_limit_at(handler, external_id):
    """Make the handler's upsert of store product `external_id` meet the soft time limit."""
    upsert_product = handler.upsert_product

    async def upsert(integration, external_product):
        if external_product.id == external_id:
            raise SoftTimeLimitExceeded()
        return await upsert_product(integration, external_product)

    handler.upsert_product = upsert


async def a_migrated_store(db, merchant, post_ids):
    """A WooCommerce store whose products are linked as (X, X): migration cbc9741ade41's form."""
    store = await a_store(db, merchant, EcommercePlatform.WOOCOMMERCE, "https://shop.example.com")
    for post_id in post_ids:
        product = await a_product(db, merchant, f"SKU-{post_id}", name=f"Item {post_id}", price="10.00")
        await a_link(db, product, store, post_id, post_id)
    return store


async def links_of_store(db, store):
    statement = (
        select(ProductIntegrationLink)
        .where(ProductIntegrationLink.integration_id == store.id)
        .execution_options(populate_existing=True)
    )
    return list((await db.execute(statement)).scalars().all())


def the_store_returns(sync, post_ids):
    sync.store(
        EcommercePlatform.WOOCOMMERCE,
        [woocommerce_item(sync, post_id, sku=f"SKU-{post_id}", title=f"Item {post_id}") for post_id in post_ids],
    )


# =====================================================================
# The soft time limit
# =====================================================================


class TestTheSoftTimeLimitIsNotAProductsError:
    async def test_it_ends_the_one_pass_sync(self, sync, db, merchant, shop):
        sync.store(
            EcommercePlatform.SHOPIFY,
            [
                shopify_item(sync, "gid-a", "A-1"),
                shopify_item(sync, "gid-b", "B-1"),
                shopify_item(sync, "gid-c", "C-1"),
            ],
        )
        handler = sync.handler(db)
        stopped_by_the_soft_time_limit_at(handler, "gid-b")

        with pytest.raises(SoftTimeLimitExceeded):
            await handler.sync_all_products(shop, "full")

        assert dict(handler.skipped) == {}
        assert "C-1" not in await products_by_sku(db, merchant.id)  # the sync stopped there

    async def test_it_ends_a_chunk(self, sync, db, merchant, shop):
        """The chunk task retries a chunk cut off by its soft time limit (_sync_chunk)."""
        handler = sync.handler(db)
        stopped_by_the_soft_time_limit_at(handler, "gid-b")

        with pytest.raises(SoftTimeLimitExceeded):
            await handler.upsert_products(
                shop, [shopify_item(sync, "gid-a", "A-1"), shopify_item(sync, "gid-b", "B-1")]
            )

        assert dict(handler.skipped) == {}


# =====================================================================
# The mass-unlink guard counts store items
# =====================================================================


class TestTheGuardCountsStoreItems:
    async def test_a_migrated_store_missing_most_of_its_products_is_refused(self, sync, db, merchant):
        """30 products linked as (X, X); the store returns 12: 18 of 30 missing, more than half."""
        post_ids = [str(100 + n) for n in range(30)]
        store = await a_migrated_store(db, merchant, post_ids)
        the_store_returns(sync, post_ids[:12])

        with pytest.raises(sync.SyncError, match="18 of the 30 linked store items"):
            await sync.handler(db).sync_all_products(store, "full")

        migrated = [link for link in await links_of_store(db, store) if link.external_variant_id is not None]
        assert len(migrated) == 30
        assert all(link.sync_enabled for link in migrated)  # nothing was unlinked

    async def test_a_migrated_store_missing_less_than_half_completes_its_full_sync(self, sync, db, merchant):
        """30 linked as (X, X); the store returns 16: 14 of 30 missing, less than half."""
        post_ids = [str(100 + n) for n in range(30)]
        store = await a_migrated_store(db, merchant, post_ids)
        the_store_returns(sync, post_ids[:16])

        result = await sync.handler(db).sync_all_products(store, "full")

        assert result == (0, 16, 30)  # the 14 gone and the 16 replaced (X, X) links are disabled
        active = sorted(
            (link.external_product_id, link.external_variant_id)
            for link in await links_of_store(db, store)
            if link.sync_enabled
        )
        assert active == [(post_id, None) for post_id in post_ids[:16]]


# =====================================================================
# A skipped product keeps its links
# =====================================================================


class TestASkippedProductKeepsItsLinks:
    async def test_a_link_in_the_migrated_form_is_kept(self, sync, db, merchant):
        """The new (105, None) link of post 105 is refused: the product is skipped, and keeps (105, 105)."""
        post_ids = [str(100 + n) for n in range(12)]
        store = await a_migrated_store(db, merchant, post_ids)
        refused_id = (await products_by_sku(db, merchant.id))["SKU-105"].id
        await db.execute(
            text(
                "CREATE TRIGGER refuse_a_link BEFORE INSERT ON product_integration_links "
                "WHEN NEW.external_product_id = '105' AND NEW.external_variant_id IS NULL "
                "BEGIN SELECT RAISE(ABORT, 'refused by the test'); END"
            )
        )
        await db.commit()
        the_store_returns(sync, post_ids)

        handler = sync.handler(db)
        result = await handler.sync_all_products(store, "full")

        assert result == (0, 11, 11)  # only the 11 replaced (X, X) links are disabled
        assert dict(handler.skipped) == {sync.handlers.SKIP_NOT_SAVED: 1}
        assert [
            (link.external_product_id, link.external_variant_id, link.sync_enabled)
            for link in await links_of(db, refused_id)
        ] == [("105", "105", True)]
        active = sorted(
            (link.external_product_id, link.external_variant_id)
            for link in await links_of_store(db, store)
            if link.sync_enabled
        )
        assert active == sorted([(post_id, None) for post_id in post_ids if post_id != "105"] + [("105", "105")])

    async def test_a_skipped_products_variants_are_judged_by_what_the_store_returned(self, sync, db, merchant, shop):
        """The variants the store still lists keep their links; one it no longer lists is unlinked as usual."""
        tee = await a_product(db, merchant, "TEE-M", name="T-shirt")
        await a_link(db, tee, shop, "gid-tee", "gid-tee-m")
        await a_link(db, tee, shop, "gid-tee", "gid-tee-old")
        tee_id = tee.id
        variant = sync.ExternalProductVariant(id="gid-tee-m", title="M", price=20.0, sku="TEE-M")
        # The engine fixture's trigger refuses a product renamed "Refused": the T-shirt is skipped
        sync.store(
            EcommercePlatform.SHOPIFY,
            [
                sync.ExternalProduct(
                    id="gid-tee", title="Refused", price=20.0, variants=[variant], variants_complete=True
                ),
                shopify_item(sync, "gid-b", "B-1"),
            ],
        )

        handler = sync.handler(db)
        result = await handler.sync_all_products(shop, "full")

        assert result == (1, 0, 1)
        assert dict(handler.skipped) == {sync.handlers.SKIP_NOT_SAVED: 1}
        assert sorted((link.external_variant_id, link.sync_enabled) for link in await links_of(db, tee_id)) == [
            ("gid-tee-m", True),
            ("gid-tee-old", False),
        ]
