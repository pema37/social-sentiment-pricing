"""store with a sentiment what the analysis answered

Revision ID: sentiment_analysis_001
Revises: outcome_stores_001
Create Date: 2026-12-29

sentiments.sentiment_label, confidence and analyzer (models/sentiment.py, BUG-392). They stay NULL in the
older rows, which are read as until now. No default, so no row is rewritten.
"""

import sqlalchemy as sa

from alembic import op

revision = "sentiment_analysis_001"
down_revision = "outcome_stores_001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # In a transaction of its own (this commits the migrations before it). While one transaction locked the
    # tables of several migrations, it and a job of the running version could wait for each other.
    with op.get_context().autocommit_block():
        pass
    op.add_column("sentiments", sa.Column("sentiment_label", sa.String(length=20), nullable=True))
    op.add_column("sentiments", sa.Column("confidence", sa.Numeric(precision=4, scale=3), nullable=True))
    op.add_column("sentiments", sa.Column("analyzer", sa.String(length=20), nullable=True))


def downgrade() -> None:
    op.drop_column("sentiments", "analyzer")
    op.drop_column("sentiments", "confidence")
    op.drop_column("sentiments", "sentiment_label")
