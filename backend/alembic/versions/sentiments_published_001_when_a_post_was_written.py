"""a score knows when its post was written

Revision ID: sentiments_published_001
Revises: competitor_checks_001
Create Date: 2026-12-31

A column sentiments.published_at (BUG-739). A score had only the time it was made. A new product's first fetch
takes posts of any age and scores them all at once, so months-old posts counted as today's in the charts, the
alerts and the pages about crises.

The scores there are get the time of the stored post with their product and link. On a busy or slow table that
step gives up: the log has an error, and those scores count from the time they were made, as before. Made-up
posts (BUG-1111) are left out: a database that has them has millions.

If the column cannot be made because the table is busy, this fails, and start.sh tries it again.
"""

import logging

import sqlalchemy as sa

from alembic import op

revision = "sentiments_published_001"
down_revision = "competitor_checks_001"
branch_labels = None
depends_on = None

TOOK_TOO_LONG = ("55P03", "57014")  # lock_timeout, statement_timeout

logger = logging.getLogger("alembic.sentiments_published_001")


def upgrade() -> None:
    # In a transaction of its own: outcome_stores_001 says why.
    with op.get_context().autocommit_block():
        pass

    # Everybody who reads the table waits while this waits for its lock, so it does not wait for long.
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column("sentiments", sa.Column("published_at", sa.DateTime(timezone=True)), if_not_exists=True)
    # The lock ends here: the running version reads and writes the table during the next step.
    with op.get_context().autocommit_block():
        pass

    # A deploy runs this before the new version answers its health check, which waits for minutes only.
    try:
        with op.get_bind().begin_nested():
            op.execute("SET LOCAL lock_timeout = '10s'")
            op.execute("SET LOCAL statement_timeout = '40s'")
            op.execute(r"""
                UPDATE sentiments AS score SET published_at = post.published_at
                FROM social_mentions AS post
                WHERE post.product_id = score.product_id AND post.url = score.url
                  AND post.source_id NOT LIKE 'mock\_%'
                  AND post.published_at < score.analyzed_at
            """)
            # The migrations after this one can run in the same transaction.
            op.execute("SET LOCAL lock_timeout TO DEFAULT")
            op.execute("SET LOCAL statement_timeout TO DEFAULT")
    except sa.exc.DBAPIError as error:
        if getattr(error.orig, "pgcode", None) not in TOOK_TOO_LONG:
            raise
        logger.error(
            "The stored scores have no published_at: the table is busy or slow. They count from the time they were "
            "made. New scores have it."
        )


def downgrade() -> None:
    op.drop_column("sentiments", "published_at")
