# backend/api/v1/routes/pricing/settings.py
"""
Pricing settings endpoints.

FIX (2026-01-24): After updating settings, re-process pending recommendations
with the new thresholds. This ensures that when a user changes auto-approve
thresholds (e.g., from 10% to 75%), existing PENDING recommendations are
immediately evaluated against the new settings instead of staying stuck.

CHANGED (2026-12-16, apply-b, review F-M2): saving the settings changes the settings and
nothing else. The 2026-01-24 re-processing applied, and pushed to the store, every pending
recommendation the new thresholds let through while the page said "Settings saved". The
hourly job checks the pending recommendations again (see update_settings).

FIX (2026-12-16, apply-b): a first save stores the nulls it is sent (the blackout hours the
merchant cleared were stored as 0-6 UTC), and a null for a setting that cannot be empty is
refused (422).
"""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.rate_limit import WRITE_RATE_LIMIT, limiter
from db.session import get_session
from models.pricing_settings import PricingSettings
from models.user import User
from schemas.pricing import (
    PricingSettingsResponse,
    PricingSettingsUpdate,
)
from services.pricing.approval_service import ApprovalService

router = APIRouter()

# The settings that cannot be empty (their columns are NOT NULL): a null posted for one is
# refused before anything is written.
_SETTINGS_THAT_CANNOT_BE_EMPTY = frozenset(
    column.name for column in PricingSettings.__table__.columns if not column.nullable
)


@router.get("/settings", response_model=PricingSettingsResponse)
async def get_settings(
    request: Request,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Get pricing settings for current user."""
    stmt = select(PricingSettings).where(PricingSettings.user_id == current_user.id)
    result = await db.execute(stmt)
    settings = result.scalars().first()

    if not settings:
        settings = PricingSettings(user_id=current_user.id)
        db.add(settings)
        await db.commit()
        await db.refresh(settings)

    return settings


@router.patch("/settings", response_model=PricingSettingsResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def update_settings(
    request: Request,
    data: PricingSettingsUpdate,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Update pricing settings: the settings, and nothing else. Answers with the saved settings.

    No price is applied here (review F-M2). What the scheduled jobs (workers/celery_app.py) apply
    later, under the settings as saved:
      * workers.tasks.pricing_tasks.generate_all_recommendations (hourly, at minute 0): the
        PENDING recommendations that qualify now (ApprovalService.process_auto_approvals; until
        2026-12-29 only those of merchants with an active pricing rule, BUG-931), and those it
        generates that qualify;
      * workers.tasks.pricing_tasks.check_competitor_prices (at minutes 15 and 45): the
        recommendations it has generated (generate_recommendation_for_product) that qualify. A
        product with a PENDING recommendation gets no new one until the merchant decides or it
        expires (recommendation_valid_hours, 48 by default);
      * workers.tasks.pricing_tasks.apply_stuck_recommendations (every 15 minutes): only
        recommendations already AUTO_APPROVED.

    A first save writes the new row before the posted values, so they go out as an UPDATE, which
    stores a null as NULL. In an INSERT the ORM leaves out a None whose column has a default:
    blackout hours cleared on a first save were stored as 0-6 UTC, and automatic applies were
    held back every night. (blackout_hours_start and blackout_hours_end are the only settings
    that may be empty and default to a value; since 2026-12-30 the model keeps their None in an
    INSERT too.) A null for a setting that cannot be empty is
    refused (422) before anything is written: a first save stored the default in its place, and
    a later save failed the commit (503, "A database error occurred").
    """
    user_id = current_user.id
    update_data = data.model_dump(exclude_unset=True)

    empty = [key for key, value in update_data.items() if value is None and key in _SETTINGS_THAT_CANNOT_BE_EMPTY]
    if empty:
        raise HTTPException(status_code=422, detail=f"These settings cannot be empty: {', '.join(empty)}.")

    stmt = select(PricingSettings).where(PricingSettings.user_id == user_id)
    result = await db.execute(stmt)
    settings = result.scalars().first()

    if not settings:
        settings = PricingSettings(user_id=user_id)
        db.add(settings)
        await db.flush()

    for key, value in update_data.items():
        setattr(settings, key, value)
    settings.updated_at = datetime.now(UTC)  # the column has no onupdate (BUG-1152)

    db.add(settings)
    await db.commit()
    await db.refresh(settings)
    return PricingSettingsResponse.model_validate(settings)


@router.get("/stats")
async def get_pricing_stats(
    request: Request,
    days: int = Query(default=30, ge=1, le=365),
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Counts of the recommendations of the last `days`. auto_approval_ratio is the share of the decided ones
    (approved, applied or rejected) that were approved without the merchant, 0.0 to 1.0.
    """
    service = ApprovalService(db)
    return await service.get_approval_stats(current_user.id, days)
