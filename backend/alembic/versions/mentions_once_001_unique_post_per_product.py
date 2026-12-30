"""a post is stored once for a product

Revision ID: mentions_once_001
Revises: sentiment_analysis_001
Create Date: 2026-12-29

A unique index on social_mentions (product_id, source, source_id), BUG-546: two fetches of a product at the
same moment could both store a post. Where they did, one copy stays: one that is scored before one that is not,
then the oldest. Nothing in the database points at a mention's id.

The made-up posts of an old version (BUG-1111) are neither deleted nor in the index. Staging had ten million
of them on 2026-12-29, nearly all of them copies. They cannot go in a deploy's start, and whether they go is
the owner's decision.

On a table that is busy or slow this step gives up: the log has an error, and the migration ends without the
index. The application works without it, while a step that failed at every deploy would keep all later
migrations from running. To make the index by hand, once the made-up posts are gone: the three statements of
store_each_post_once(), in one transaction.
"""

import logging

import sqlalchemy as sa

from alembic import op

revision = "mentions_once_001"
down_revision = "sentiment_analysis_001"
branch_labels = None
depends_on = None

REAL_POST = r"source_id NOT LIKE 'mock\_%'"
TOOK_TOO_LONG = ("55P03", "57014")  # lock_timeout, statement_timeout

logger = logging.getLogger("alembic.mentions_once_001")


def upgrade() -> None:
    # Commits the migrations before this one. In one transaction with this one, the running version could
    # not read their tables until the index is there, and without the index their columns would go too.
    with op.get_context().autocommit_block():
        pass

    # A deploy runs this before the new version answers its health check, which waits for minutes only.
    try:
        with op.get_bind().begin_nested():
            op.execute("SET LOCAL lock_timeout = '10s'")
            op.execute("SET LOCAL statement_timeout = '40s'")
            store_each_post_once()
            # The migrations after this one can run in the same transaction.
            op.execute("SET LOCAL lock_timeout TO DEFAULT")
            op.execute("SET LOCAL statement_timeout TO DEFAULT")
    except sa.exc.DBAPIError as error:
        if getattr(error.orig, "pgcode", None) not in TOOK_TOO_LONG:
            raise
        logger.error(
            "social_mentions has no unique index: the table is busy or slow. The application works without it. "
            "The docstring of this migration says how to make it by hand."
        )


def store_each_post_once() -> None:
    # Nobody stores a post between the clean-up and the index. Reads go on.
    op.execute("LOCK TABLE social_mentions IN SHARE ROW EXCLUSIVE MODE")
    op.execute(f"""
        DELETE FROM social_mentions WHERE id IN (
            SELECT id FROM (
                SELECT id, row_number() OVER (
                    PARTITION BY product_id, source, source_id ORDER BY processed DESC, collected_at, id
                ) AS copy
                FROM social_mentions WHERE product_id IS NOT NULL AND {REAL_POST}
            ) AS posts WHERE copy > 1
        )
    """)
    op.create_index(
        "uq_social_mentions_product_source_post",
        "social_mentions",
        ["product_id", "source", "source_id"],
        unique=True,
        postgresql_where=sa.text(REAL_POST),
    )


def downgrade() -> None:
    op.drop_index("uq_social_mentions_product_source_post", table_name="social_mentions", if_exists=True)
