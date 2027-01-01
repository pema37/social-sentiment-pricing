"""The numbers of the recommendations card on the dashboard and the analytics page (2026-12-31).

Until then no test noticed when they were counted over every merchant's recommendations, over all
time, or the average change from the recommended prices.
"""

import importlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest_asyncio
from sqlmodel import SQLModel

from .conftest import SQLITE_TYPES


@pytest_asyncio.fixture
async def everything(sqlite):
    importlib.import_module("models")
    sqlite.engine.dialect.colspecs = {**sqlite.engine.dialect.colspecs, **SQLITE_TYPES}
    async with sqlite.engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)


async def test_they_are_the_merchants_own_of_the_last_days(everything, db, tables):
    models = importlib.import_module("models.price_recommendation")
    product_model = importlib.import_module("models.product").Product
    service = importlib.import_module("services.analytics.analytics_service")
    merchant, other = (
        tables.User(email=f"{name}@example.com", hashed_password="x", is_active=True) for name in ("a", "b")
    )
    db.add_all([merchant, other])
    await db.flush()
    now = datetime.now(UTC)
    for user, status, confidence, change, days_ago in (
        (merchant, "applied", "0.90", "5.00", 1),
        (merchant, "rejected", "0.60", "-4.00", 2),
        (merchant, "pending", "0.60", "2.00", 29),
        (merchant, "expired", "0.10", "80.00", 31),  # before the 30 days
        (other, "applied", "0.20", "-40.00", 1),
    ):
        product = product_model(
            user_id=user.id, name="Mug", sku=f"MUG-{confidence}{change}", current_price=Decimal("20.00")
        )
        db.add(product)
        await db.flush()
        db.add(
            models.PriceRecommendation(
                user_id=user.id,
                product_id=product.id,
                current_price=Decimal("20.00"),
                recommended_price=Decimal("21.00"),
                change_percent=Decimal(change),
                confidence_score=Decimal(confidence),
                reasoning="r",
                status=models.RecommendationStatus(status),
                valid_until=now + timedelta(days=1),
                created_at=now - timedelta(days=days_ago),
            )
        )
    await db.commit()

    answer = await service.AnalyticsService(db, merchant.id).get_recommendation_stats(days=30)

    assert answer.model_dump() == {
        "total_generated": 3,
        "total_applied": 1,
        "total_rejected": 1,
        "total_expired": 0,
        "total_pending": 1,
        "approval_rate": 50.0,
        "avg_confidence": 0.7,
        "avg_price_change_percent": 1.0,
    }
