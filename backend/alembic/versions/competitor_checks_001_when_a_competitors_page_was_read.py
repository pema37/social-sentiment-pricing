"""when a competitor's page was looked at last, and why it could not be read

Revision ID: competitor_checks_001
Revises: links_once_001
Create Date: 2026-12-31

Three columns of competitor_products for the job that reads each linked page once a day (BUG-1146,
workers/tasks/competitor_tasks.py). No row changes: until its first look a listing has none of them.

On a busy table this fails, and start.sh tries it again.
"""

import sqlalchemy as sa

from alembic import op

revision = "competitor_checks_001"
down_revision = "links_once_001"
branch_labels = None
depends_on = None

TABLE = "competitor_products"


def upgrade() -> None:
    # In a transaction of its own: outcome_stores_001 says why.
    with op.get_context().autocommit_block():
        pass

    # Everybody who reads the table waits while this waits for its lock, so it does not wait for long.
    op.execute("SET LOCAL lock_timeout = '10s'")
    # if_not_exists: ie004 names a last_checked_at that no migration has made.
    op.add_column(TABLE, sa.Column("last_checked_at", sa.DateTime(timezone=True)), if_not_exists=True)
    op.add_column(
        TABLE, sa.Column("check_failures", sa.Integer(), nullable=False, server_default="0"), if_not_exists=True
    )
    op.add_column(TABLE, sa.Column("last_check_error", sa.String(500)), if_not_exists=True)
    # The migrations after this one can run in the same transaction.
    op.execute("SET LOCAL lock_timeout TO DEFAULT")


def downgrade() -> None:
    for column in ("last_check_error", "check_failures", "last_checked_at"):
        op.drop_column(TABLE, column)
