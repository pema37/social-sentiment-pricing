# backend/api/v1/routes/pricing/_helpers.py
"""
API Helper Functions - Shared utilities for pricing route handlers.

FIX (2026-01-28) Priority 3: Added specific HTTP status codes for different
error types. Previously all errors returned 400, causing frontend to show
generic "Invalid request" message.

FIX (2026-12-11, round 2b): a code with a mapped message always answers with it
(pricing-r3-12: the service's raw message replaced it whenever it was longer, so the
store's own error text replaced "Reconnect your store"), except OUT_OF_BOUNDS, whose
message names the price and the bounds. The daily-limit texts name no plan (the limit
is the merchant's own setting). The codes of a price push answer as such:
VARIANT_PRICES_DIFFER 409 with the push service's text, ALL_PLATFORMS_FAILED /
METADATA_FLUSH_FAILED / EXCEPTION 502 (until now 400 with the store's text), and
APPLY_CONFLICT (the recommendation changed during its apply) 409. VARIANT_PRICE_UNKNOWN answers
as VARIANT_PRICES_DIFFER does, with a text of its own (BUG-674).

FIX (2026-12-16, push-a): STORE_RATE_LIMITED (every store link refused the push for its rate
limit, so no store changed anything) answers 429 with the push service's fixed text, which says
to try again later. It was ALL_PLATFORMS_FAILED, 502 "Failed to update price in your store". A
push that one link took before another was rate limited is still ALL_PLATFORMS_FAILED.

FIX (2026-12-16, apply-b): the messages moved to services/pricing/approval_messages.py, which
the failure notes of the automatic applies use too (one text per code). A code with no text of
its own answers with one generic text, not the service's message. DAILY_LIMIT_REACHED says the
limit holds back automatic changes only (review F2: the merchant's approvals are never refused
by it).

This file provides:
1. RecommendationError class hierarchy for route-level validation
2. approval_error_to_http() for converting service-layer ApprovalErrors
3. Helper functions like get_recommendation_or_error()
"""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.product import Product
from services.pricing.approval_messages import APPROVAL_ERROR_MESSAGES, GENERIC_MESSAGE, approval_error_message
from services.pricing.approval_service import ApprovalError
from services.pricing.ecommerce_push_service import (
    STORE_RATE_LIMITED,
    VARIANT_PRICE_UNKNOWN,
    VARIANT_PRICES_DIFFER,
)

# ═══════════════════════════════════════════════════════════════════════════════
# EXCEPTION CLASSES (for route-level validation)
# ═══════════════════════════════════════════════════════════════════════════════


class RecommendationError(Exception):
    """Base exception for recommendation-related errors."""

    def __init__(self, message: str, status_code: int = 400, error_code: str = "RECOMMENDATION_ERROR"):
        self.message = message
        self.status_code = status_code
        self.error_code = error_code
        super().__init__(self.message)


class RecommendationNotFoundError(RecommendationError):
    """Raised when recommendation doesn't exist."""

    def __init__(self, recommendation_id: UUID):
        super().__init__(
            message=f"Recommendation {recommendation_id} not found",
            status_code=404,
            error_code="RECOMMENDATION_NOT_FOUND",
        )


class RecommendationExpiredError(RecommendationError):
    """Raised when recommendation has expired."""

    def __init__(self, recommendation_id: UUID | None = None):
        super().__init__(
            message="This price recommendation has expired. Please generate a new one.",
            status_code=410,  # 410 Gone - resource no longer available
            error_code="RECOMMENDATION_EXPIRED",
        )


class RecommendationAlreadyProcessedError(RecommendationError):
    """Raised when recommendation was already approved/rejected."""

    def __init__(self, recommendation_id: UUID | None = None, current_status: str = "processed"):
        super().__init__(
            message=f"This recommendation has already been {current_status}.",
            status_code=409,  # 409 Conflict - resource state conflict
            error_code="RECOMMENDATION_ALREADY_PROCESSED",
        )


class ProductNotFoundError(RecommendationError):
    """Raised when the product for a recommendation doesn't exist."""

    def __init__(self, product_id: UUID):
        super().__init__(message=f"Product {product_id} not found", status_code=404, error_code="PRODUCT_NOT_FOUND")


class IntegrationNotFoundError(RecommendationError):
    """Raised when no active integration exists for price push."""

    def __init__(self):
        super().__init__(
            message="No store connected. Please connect your Shopify or WooCommerce store under Integrations.",
            status_code=422,
            error_code="INTEGRATION_NOT_FOUND",
        )


class IntegrationNotActiveError(RecommendationError):
    """Raised when integration exists but is not active."""

    def __init__(self, platform: str = "store"):
        super().__init__(
            message=f"Your {platform} connection is inactive. Please reconnect under Integrations.",
            status_code=422,
            error_code="INTEGRATION_NOT_ACTIVE",
        )


class ProductNotLinkedError(RecommendationError):
    """Raised when product is not linked to store."""

    def __init__(self, product_name: str = "Product"):
        super().__init__(
            message=f"'{product_name}' is not linked to your store. Go to Products → Edit → Link to Store.",
            status_code=422,
            error_code="PRODUCT_NOT_LINKED",
        )


class PricePushFailedError(RecommendationError):
    """Raised when pushing price to store fails."""

    def __init__(self, product_name: str = "Product", reason: str = "Unknown error"):
        super().__init__(
            message=f"Failed to update price for '{product_name}': {reason}",
            status_code=502,  # 502 Bad Gateway - upstream service failed
            error_code="PRICE_PUSH_FAILED",
        )


class UnauthorizedError(RecommendationError):
    """Raised when user doesn't own the recommendation."""

    def __init__(self):
        super().__init__(
            message="You don't have permission to access this recommendation",
            status_code=403,
            error_code="UNAUTHORIZED",
        )


# ═══════════════════════════════════════════════════════════════════════════════
# SERVICE ERROR CONVERSION
# Maps ApprovalError codes from approval_service.py to HTTP responses
# ═══════════════════════════════════════════════════════════════════════════════

# Mapping from ApprovalService error codes to HTTP status codes
ERROR_CODE_TO_STATUS = {
    # Not found errors -> 404
    "NOT_FOUND": 404,
    "RECOMMENDATION_NOT_FOUND": 404,
    "PRODUCT_NOT_FOUND": 404,
    # State conflict errors -> 409
    "INVALID_STATUS": 409,
    "RECOMMENDATION_ALREADY_PROCESSED": 409,
    "ALREADY_APPLIED": 409,
    "ALREADY_APPROVED": 409,
    "ALREADY_REJECTED": 409,
    "APPLY_IN_PROGRESS": 409,
    "APPLY_CONFLICT": 409,
    "REQUIRES_REVIEW": 409,
    VARIANT_PRICES_DIFFER: 409,
    VARIANT_PRICE_UNKNOWN: 409,
    # Expired -> 410
    "RECOMMENDATION_EXPIRED": 410,
    "EXPIRED": 410,
    # Validation/config errors -> 422
    "NO_ACTIVE_INTEGRATION_LINK": 422,
    "PRODUCT_NOT_LINKED": 422,
    "INTEGRATION_NOT_FOUND": 422,
    "INTEGRATION_NOT_ACTIVE": 422,
    "OUT_OF_BOUNDS": 422,
    # Rate limits -> 429
    "DAILY_LIMIT_REACHED": 429,
    "RATE_LIMIT": 429,
    # push-a: every store link refused the push for its rate limit, so no store changed
    # anything, and the apply can be tried again later (a 429, like the store's own answer,
    # not a 502).
    STORE_RATE_LIMITED: 429,
    # External service failures -> 502
    "PLATFORM_PUSH_FAILED": 502,
    "PRICE_PUSH_FAILED": 502,
    "STORE_ERROR": 502,
    "CREDENTIALS_INVALID_RECONNECT_REQUIRED": 502,
    "ALL_PLATFORMS_FAILED": 502,
    "METADATA_FLUSH_FAILED": 502,
    "EXCEPTION": 502,
    # Auth errors -> 403
    "UNAUTHORIZED": 403,
    "NOT_OWNER": 403,
}

# User-friendly messages for error codes: services/pricing/approval_messages.py (apply-b,
# 2026-12-16), which ApprovalService's failure notes use too, and one that only an answer needs.
# Kept under this name for its importers.
ERROR_CODE_TO_MESSAGE = {
    # An automatic apply that a check leaves for the merchant (2026-12-23). No note is written of
    # it, so approval_messages.py has no text; a text it gets there wins over this one.
    "REQUIRES_REVIEW": (
        "This price change was not applied automatically. Review the recommendation, then approve or reject it."
    ),
    **APPROVAL_ERROR_MESSAGES,
}


def approval_error_to_http(error: ApprovalError) -> HTTPException:
    """
    Convert ApprovalError from approval_service.py to HTTPException.

    Maps error codes to appropriate HTTP status codes and provides
    user-friendly messages with structured detail for frontend parsing.

    The message is approval_error_message()'s (services/pricing/approval_messages.py), the text
    the failure notes of the automatic applies carry too: the code's fixed text (2026-12-11,
    pricing-r3-12: until then the service's raw message won whenever it was longer, and for a
    push that carried the store's own error text), OUT_OF_BOUNDS's own message, which names the
    price and the bounds, and for a code with no text one generic text (apply-b, 2026-12-16:
    until then the service's own message). REQUIRES_REVIEW has its text in ERROR_CODE_TO_MESSAGE.
    The routes log the raw message.

    Args:
        error: ApprovalError from ApprovalService

    Returns:
        HTTPException with structured detail containing message and error_code
    """
    error_code = getattr(error, "error_code", "UNKNOWN_ERROR")
    original_message = getattr(error, "message", str(error))

    # Get HTTP status code (default to 400)
    status_code = ERROR_CODE_TO_STATUS.get(error_code, 400)
    if error_code in APPROVAL_ERROR_MESSAGES:
        message = approval_error_message(error_code, original_message)
    else:
        message = ERROR_CODE_TO_MESSAGE.get(error_code, GENERIC_MESSAGE)

    return HTTPException(status_code=status_code, detail={"message": message, "error_code": error_code})


# ═══════════════════════════════════════════════════════════════════════════════
# HELPER FUNCTIONS (for route handlers)
# ═══════════════════════════════════════════════════════════════════════════════


async def get_recommendation_or_error(db: AsyncSession, recommendation_id: UUID, user_id: UUID) -> PriceRecommendation:
    """
    Fetch a recommendation and validate ownership.

    Raises appropriate exceptions with specific HTTP status codes:
    - 404: Recommendation not found
    - 403: User doesn't own recommendation
    - 410: Recommendation expired
    - 409: Recommendation already processed

    Returns:
        PriceRecommendation if valid and pending
    """
    stmt = select(PriceRecommendation).where(PriceRecommendation.id == recommendation_id)
    result = await db.execute(stmt)
    recommendation = result.scalars().first()

    if not recommendation:
        raise RecommendationNotFoundError(recommendation_id)

    if recommendation.user_id != user_id:
        raise UnauthorizedError()

    # Check if already processed
    if recommendation.status == RecommendationStatus.APPROVED:
        raise RecommendationAlreadyProcessedError(recommendation_id, "approved")

    if recommendation.status == RecommendationStatus.REJECTED:
        raise RecommendationAlreadyProcessedError(recommendation_id, "rejected")

    if recommendation.status == RecommendationStatus.APPLIED:
        raise RecommendationAlreadyProcessedError(recommendation_id, "applied")

    if recommendation.status == RecommendationStatus.EXPIRED:
        raise RecommendationExpiredError(recommendation_id)

    # Check if valid_until has passed (even if status not updated yet)
    if recommendation.valid_until and recommendation.valid_until < datetime.now(UTC):
        raise RecommendationExpiredError(recommendation_id)

    return recommendation


async def get_product_or_error(db: AsyncSession, product_id: UUID, user_id: UUID) -> Product:
    """
    Fetch a product and validate ownership.

    Raises:
    - 404: Product not found
    - 403: User doesn't own product
    """
    stmt = select(Product).where(Product.id == product_id)
    result = await db.execute(stmt)
    product = result.scalars().first()

    if not product:
        raise ProductNotFoundError(product_id)

    if product.user_id != user_id:
        raise UnauthorizedError()

    return product


def raise_http_exception(error: RecommendationError) -> HTTPException:
    """
    Convert RecommendationError to FastAPI HTTPException with structured detail.

    Response format:
    {
        "detail": {
            "message": "Human-readable error message",
            "error_code": "MACHINE_READABLE_CODE"
        }
    }
    """
    raise HTTPException(
        status_code=error.status_code, detail={"message": error.message, "error_code": error.error_code}
    )
