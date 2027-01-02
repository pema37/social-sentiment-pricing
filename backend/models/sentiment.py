# backend/models/sentiment.py

import uuid as uuid_lib
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import Column, DateTime, ForeignKey, func
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlmodel import Field, SQLModel


class Sentiment(SQLModel, table=True):
    __tablename__ = "sentiments"

    id: uuid_lib.UUID = Field(
        default_factory=uuid_lib.uuid4,
        sa_column=Column(PG_UUID(as_uuid=True), primary_key=True),
    )

    product_id: uuid_lib.UUID = Field(
        sa_column=Column(
            PG_UUID(as_uuid=True), ForeignKey("products.id", ondelete="CASCADE"), nullable=False, index=True
        ),
    )

    source: str = Field(max_length=50)
    raw_text: str

    compound_score: Decimal = Field(max_digits=4, decimal_places=3)
    positive_score: Decimal = Field(max_digits=4, decimal_places=3)
    negative_score: Decimal = Field(max_digits=4, decimal_places=3)
    neutral_score: Decimal = Field(max_digits=4, decimal_places=3)

    # What the analysis answered (BUG-392). NULL in rows older than these columns and in sample data: the
    # scores alone do not give them back (services/hybrid_sentiment_analyzer.py).
    sentiment_label: str | None = Field(default=None, max_length=20)
    confidence: Decimal | None = Field(default=None, max_digits=4, decimal_places=3)
    analyzer: str | None = Field(default=None, max_length=20)  # gemini, openai or vader

    author: str | None = Field(default=None, max_length=255)
    url: str | None = Field(default=None)

    analyzed_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        sa_column=Column(DateTime(timezone=True), nullable=False),
    )
    # When the post was written. NULL when that is not known, as for a text that somebody had analysed.
    published_at: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )


# The time that a score counts for (BUG-739). A new product's first fetch takes posts of any age, and all of them are
# scored today: by analyzed_at they were today's mood.
written_at = func.coalesce(Sentiment.published_at, Sentiment.analyzed_at)
