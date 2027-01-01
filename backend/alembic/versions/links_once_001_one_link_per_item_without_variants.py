"""a store item without variants is linked once

Revision ID: links_once_001
Revises: mentions_once_001
Create Date: 2026-12-31

A unique index on product_integration_links (integration_id, external_product_id) for the links without a
variant (BUG-841). The table's unique key has the variant in it, and to that key two NULLs differ: an item of
a WooCommerce store could be linked twice, by hand or by two writers at the same moment.

Where it was, one link stays: one whose sync is on before one whose sync is off, then the one a price was
pushed through last, then the merchant's own product's before that of a product a sync has made of the item
(its SKU is WOOCOMMERCE-<the item's id>), then the one whose price was read last, then the oldest. Each link
that goes is in the log, with its product. Nothing in the database points at a link's id.

On a busy table this fails, and start.sh tries it again. The application works without the index.
"""

import logging

import sqlalchemy as sa

from alembic import op

revision = "links_once_001"
down_revision = "mentions_once_001"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.links_once_001")


def upgrade() -> None:
    # In a transaction of its own: outcome_stores_001 says why.
    with op.get_context().autocommit_block():
        pass

    # Nobody links an item between the clean-up and the index. Reads go on. While this waits for a sync that
    # is storing its links, everybody else who writes one waits too, so it does not wait for long.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.execute("LOCK TABLE product_integration_links IN SHARE ROW EXCLUSIVE MODE")
    second_links = sa.text("""
        DELETE FROM product_integration_links WHERE id IN (
            SELECT id FROM (
                SELECT link.id, row_number() OVER (
                    PARTITION BY link.integration_id, link.external_product_id
                    ORDER BY link.sync_enabled DESC,
                             link.last_price_push_at DESC NULLS LAST,
                             product.sku IS NOT DISTINCT FROM ('WOOCOMMERCE-' || link.external_product_id),
                             link.last_price_pull_at DESC NULLS LAST,
                             link.created_at, link.id
                ) AS place
                FROM product_integration_links AS link LEFT JOIN products AS product ON product.id = link.product_id
                WHERE link.external_variant_id IS NULL
            ) AS links WHERE place > 1
        )
        RETURNING id, product_id, integration_id, external_product_id
    """)
    for link, product, store, item in op.get_bind().execute(second_links):
        logger.warning(
            "Removed link %s of product %s: item %s of integration %s has another link", link, product, item, store
        )
    op.create_index(
        "uq_link_integration_item_without_variant",
        "product_integration_links",
        ["integration_id", "external_product_id"],
        unique=True,
        postgresql_where=sa.text("external_variant_id IS NULL"),
    )
    # The migrations after this one can run in the same transaction.
    op.execute("SET LOCAL lock_timeout TO DEFAULT")


def downgrade() -> None:
    op.drop_index("uq_link_integration_item_without_variant", table_name="product_integration_links")
