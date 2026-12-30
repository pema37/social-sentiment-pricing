"""store when an account's e-mail address was confirmed

Revision ID: email_verified_001
Revises: restore_tables_001
Create Date: 2026-12-29

users.email_verified_at (models/user.py, BUG-914). It is NULL for every account there is: nobody has
confirmed an address yet, so no alert e-mail goes out before its owner does. No default, so no row is
rewritten.
"""

import sqlalchemy as sa

from alembic import op

revision = "email_verified_001"
down_revision = "restore_tables_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # In a transaction of its own (this commits the migrations before it). While one transaction locked the
    # tables of several migrations, it and a job of the running version could wait for each other.
    with op.get_context().autocommit_block():
        pass
    op.add_column("users", sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "email_verified_at")
