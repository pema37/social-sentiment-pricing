# backend/models/price_history.py
"""
Price History Model - Tracks all price changes with audit trail.
"""

from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import Column, DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlmodel import Field, SQLModel


class ChangeReason(StrEnum):
    MANUAL = "manual"  # User manually changed price
    RECOMMENDATION_APPLIED = "recommendation_applied"  # Auto or approved recommendation
    COMPETITOR_RESPONSE = "competitor_response"  # Reacting to competitor
    SCHEDULED = "scheduled"  # Scheduled price change
    ROLLBACK = "rollback"  # Reverted a previous change
    SYNC = "sync"  # Synced from e-commerce platform
    INITIAL = "initial"  # Initial price when product created
    IMPORT = "import"  # Product import (CSV/JSON) updated an existing product


class PriceHistory(SQLModel, table=True):
    __tablename__ = "price_history"

    id: UUID = Field(default_factory=uuid4, sa_column=Column(PG_UUID(as_uuid=True), primary_key=True))

    # Ownership. The names of the two constraints are those of the migration batch24_001.
    user_id: UUID = Field(
        sa_column=Column(
            PG_UUID(as_uuid=True), ForeignKey("users.id", name="fk_price_history_user_id"), nullable=False, index=True
        )
    )
    product_id: UUID = Field(
        sa_column=Column(
            PG_UUID(as_uuid=True),
            ForeignKey("products.id", name="fk_price_history_product_id"),
            nullable=False,
            index=True,
        )
    )

    # Price data
    old_price: Decimal = Field(decimal_places=2)
    new_price: Decimal = Field(decimal_places=2)
    change_percent: Decimal = Field(decimal_places=2)

    # Audit trail - store as string to avoid PostgreSQL enum issues
    change_reason: str = Field(default=ChangeReason.MANUAL.value, sa_column=Column(String(50), nullable=False))
    recommendation_id: UUID | None = Field(
        default=None,
        sa_column=Column(PG_UUID(as_uuid=True), nullable=True),
        description="Links to the recommendation that triggered this change",
    )

    # Revenue tracking
    revenue_before: Decimal | None = Field(default=None, decimal_places=2)
    revenue_after: Decimal | None = Field(default=None, decimal_places=2)
    revenue_impact: Decimal | None = Field(default=None, decimal_places=2)

    # Timestamps - use naive datetime for TIMESTAMP WITHOUT TIME ZONE
    created_at: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC))
    )

    class Config:
        use_enum_values = True
