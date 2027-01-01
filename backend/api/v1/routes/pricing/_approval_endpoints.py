# backend/api/v1/routes/pricing/_approval_endpoints.py
"""
Approval workflow endpoints: approve, reject, apply.
These are write operations that modify recommendation status and push prices.

FIX (2026-01-27): Added structured error responses with error codes and
user-friendly messages for better UX.

FIX (2026-12-11, round 2b): a ValueError is answered with a fixed text (it was answered
with its own text) and logged; an ApprovalError's raw message is logged by every route,
since the answer carries the code's mapped message (_helpers.approval_error_to_http).
"""

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.deps import get_current_user
from core.rate_limit import ANALYSIS_RATE_LIMIT, WRITE_RATE_LIMIT, limiter
from db.session import get_session
from models.user import User
from schemas.pricing import (
    PriceRecommendationResponse,
    RecommendationApprove,
    RecommendationReject,
)
from services.pricing.approval_service import ApprovalError, ApprovalService

from ._helpers import approval_error_to_http

router = APIRouter()
logger = logging.getLogger(__name__)


@router.post("/recommendations/{recommendation_id}/approve", response_model=PriceRecommendationResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def approve_recommendation(
    request: Request,
    recommendation_id: UUID,
    data: RecommendationApprove = None,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Approve a pending recommendation AND apply the price change.

    This is an atomic operation - either both approval and price push succeed,
    or everything is rolled back.

    Possible error codes:
    - NO_ACTIVE_INTEGRATION_LINK: Product not linked to any store
    - INTEGRATION_NOT_ACTIVE (422): The connection of a linked store is in error; nothing pushed
    - VARIANT_PRICES_DIFFER (409): The product's variants have different store prices; nothing pushed
    - VARIANT_PRICE_UNKNOWN (409): The store price of one variant is not known yet; nothing pushed
    - PLATFORM_PUSH_FAILED / ALL_PLATFORMS_FAILED / EXCEPTION (502): The store did not take the price
    - STORE_RATE_LIMITED (429): The store refused the price for its rate limit; try again later
    - METADATA_FLUSH_FAILED (502): The store took the price, but it could not be recorded
    - CREDENTIALS_INVALID_RECONNECT_REQUIRED: The store refused the stored credentials
    - OUT_OF_BOUNDS: The recommended price is outside the product's (or rule's) min/max now
    - RECOMMENDATION_EXPIRED: Recommendation is past its valid_until date
    - INVALID_STATUS: Recommendation is not in PENDING status
    - APPLY_IN_PROGRESS: Another request is applying this recommendation right now
    - APPLY_CONFLICT (409): The store has the price, but the recommendation changed meanwhile
    - NOT_FOUND: Recommendation doesn't exist or belongs to another user

    The merchant approves here: the checks of the automatic paths (Auto-Pricing opt-in,
    approval thresholds) do not apply (automatic=False), nor does the daily limit of automatic
    price changes (apply-b, 2026-12-16, review F2: it answered DAILY_LIMIT_REACHED, 429, from
    the merchant's 4th approval of a day with the default limit of 3). The applied
    recommendation stores the merchant as reviewed_by, so it uses none of that limit.
    """
    service = ApprovalService(db)

    try:
        # Use atomic auto_approve_and_apply for single-commit behavior
        recommendation = await service.auto_approve_and_apply(recommendation_id, current_user.id, automatic=False)
        logger.info(f"Recommendation {recommendation_id} approved and applied by user {current_user.id}")
        return recommendation

    except ApprovalError as e:
        logger.warning(f"Approval failed for {recommendation_id}: [{e.error_code}] {e.message}")
        raise approval_error_to_http(e) from e

    except ValueError as e:
        # Legacy error handling (should not hit this path anymore). The exception's text is
        # logged, not returned (2026-12-11).
        logger.exception(f"Approval failed for {recommendation_id}")
        raise HTTPException(status_code=400, detail="Failed to approve the recommendation.") from e


@router.post("/recommendations/{recommendation_id}/reject", response_model=PriceRecommendationResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def reject_recommendation(
    request: Request,
    recommendation_id: UUID,
    data: RecommendationReject,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Reject a pending recommendation.

    Requires a reason for rejection which is stored for analytics.
    """
    service = ApprovalService(db)

    try:
        recommendation = await service.reject(recommendation_id, current_user.id, data.reason)
        logger.info(f"Recommendation {recommendation_id} rejected by user {current_user.id}: {data.reason}")
        return recommendation

    except ApprovalError as e:
        logger.warning(f"Reject failed for {recommendation_id}: [{e.error_code}] {e.message}")
        raise approval_error_to_http(e) from e

    except ValueError as e:
        logger.exception(f"Reject failed for {recommendation_id}")
        raise HTTPException(status_code=400, detail="Failed to reject the recommendation.") from e


@router.post("/recommendations/{recommendation_id}/apply", response_model=PriceRecommendationResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def apply_recommendation(
    request: Request,
    recommendation_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Apply an already-approved recommendation (push price to e-commerce).

    Note: The /approve endpoint now auto-applies, so this endpoint is mainly
    for edge cases where a recommendation was approved but not applied.

    The merchant applies here: no daily limit of automatic changes, and the applied
    recommendation stores the merchant as reviewed_by (apply-b, 2026-12-16).
    """
    service = ApprovalService(db)

    try:
        recommendation = await service.apply_price(recommendation_id, current_user.id)
        logger.info(f"Recommendation {recommendation_id} applied by user {current_user.id}")
        return recommendation

    except ApprovalError as e:
        logger.warning(f"Apply failed for {recommendation_id}: [{e.error_code}] {e.message}")
        raise approval_error_to_http(e) from e

    except ValueError as e:
        logger.exception(f"Apply failed for {recommendation_id}")
        raise HTTPException(status_code=400, detail="Failed to apply the recommendation.") from e


@router.post("/recommendations/process-auto-approvals")
@limiter.limit(ANALYSIS_RATE_LIMIT)
async def process_auto_approvals(
    request: Request,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Process all existing PENDING recommendations for auto-approval.

    This checks each pending recommendation as every automatic apply does
    (the product's Auto-Pricing opt-in, its price unchanged since the
    recommendation, the auto-approval settings) and auto-applies those that
    qualify.

    The user id is read first: a failed push rolls the session back, which
    expires current_user (FIX 2026-12-10: reading it afterwards raised and
    the route answered 500).
    """
    user_id = current_user.id
    service = ApprovalService(db)

    try:
        applied = await service.process_auto_approvals(user_id)

        results = []
        for rec in applied:
            results.append(
                {
                    "recommendation_id": str(rec.id),
                    "product_id": str(rec.product_id),
                    "status": rec.status.value if hasattr(rec.status, "value") else rec.status,
                    "recommended_price": str(rec.recommended_price),
                    "change_percent": str(rec.change_percent),
                }
            )

        failures = service.last_auto_approval_failures
        logger.info(
            f"Auto-approval processed {len(applied)} recommendations ({len(failures)} failed) for user {user_id}"
        )

        return {
            "message": f"Applied {len(applied)} recommendations",
            "applied_count": len(applied),
            "failed_count": len(failures),
            "results": results,
            "failures": failures,
        }

    except Exception as e:
        # The exception's text can carry SQL and its parameters: logged, never returned.
        logger.exception(f"Auto-approval failed for user {user_id}")
        raise HTTPException(status_code=500, detail="Failed to process auto-approvals") from e
