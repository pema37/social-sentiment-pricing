"""store with an outcome which stores took its price

Revision ID: outcome_stores_001
Revises: email_verified_001
Create Date: 2026-12-29

recommendation_outcomes.price_applied_in (models/recommendation_outcome.py, BUG-1003). It stays NULL for
the outcomes from before: they are measured by the push times of their links, as until now. No default,
so no row is rewritten.
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "outcome_stores_001"
down_revision = "email_verified_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # In a transaction of its own (this commits the migrations before it). While one transaction locked the
    # tables of several migrations, it and a job of the running version could wait for each other.
    with op.get_context().autocommit_block():
        pass
    op.add_column("recommendation_outcomes", sa.Column("price_applied_in", JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("recommendation_outcomes", "price_applied_in")
