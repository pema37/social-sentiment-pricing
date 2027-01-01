# backend/services/pricing/approval_messages.py
"""
What the merchant is told when a recommendation cannot be approved, applied or rejected: one
text per ApprovalError code (apply-b, 2026-12-16).

Used by:
  - the pricing routes (api/v1/routes/pricing/_helpers.approval_error_to_http): the answers of
    POST /recommendations/{id}/approve, /apply and /reject;
  - ApprovalService: the ApprovalError of a failed push, and what process_auto_approvals() notes
    on a recommendation it could not apply (rejection_reason, which the UI shows) and returns in
    its failures list.

An ApprovalError's own message is for the logs: it can differ from the text here (the daily
limit's count, "Cannot approve recommendation with status: ..."). It is shown for OUT_OF_BOUNDS
only (SERVICE_MESSAGE_CODES), which ApprovalService writes from fixed text and the
recommendation's own figures (the price, the bounds), and for a push that some stores took
(BUG-913, 2026-12-24): ApprovalService puts those stores' addresses after the code's text. What
a store answered is in neither (approval_service._push_failure_message, round 2b).

A code with no text here is answered with GENERIC_MESSAGE. Every code
EcommercePushService.push_price() returns has one. REQUIRES_REVIEW has none: a recommendation
the automatic checks leave for the merchant gets no answer and no note.

Until apply-b the texts were _helpers.ERROR_CODE_TO_MESSAGE, and the note and the failures list
carried the error's own message: not the store's text, but for some codes not the routes' text
either ("Product not linked to any active platform"). A failed push whose code had no text was
reported as "Failed to update price in your store. Please try again."; the routes answered any
other code without one with the service's message.
"""

from services.pricing.ecommerce_push_service import (
    INTEGRATION_NOT_ACTIVE,
    INTEGRATION_NOT_ACTIVE_MESSAGE,
    METADATA_FLUSH_FAILED,
    METADATA_FLUSH_FAILED_MESSAGE,
    STORE_RATE_LIMITED,
    STORE_RATE_LIMITED_MESSAGE,
    STORES_WITH_THE_NEW_PRICE,
    VARIANT_PRICE_UNKNOWN,
    VARIANT_PRICE_UNKNOWN_MESSAGE,
    VARIANT_PRICES_DIFFER,
    VARIANT_PRICES_DIFFER_MESSAGE,
)

# For a code with no text of its own.
GENERIC_MESSAGE = "This recommendation could not be processed. Please try again."

_PUSH_FAILED = "Failed to update price in your store. Please try again."
_NOT_LINKED = "Product is not linked to your store. Go to Products → Edit → Link to Store."
_EXPIRED = "This recommendation has expired. Please generate a new one."
_NOT_YOURS = "You don't have permission to access this recommendation"

APPROVAL_ERROR_MESSAGES: dict[str, str] = {
    "NOT_FOUND": "Recommendation not found",
    "RECOMMENDATION_NOT_FOUND": "Recommendation not found",
    "PRODUCT_NOT_FOUND": "Product not found",
    "INVALID_STATUS": "This recommendation cannot be modified in its current state",
    "RECOMMENDATION_ALREADY_PROCESSED": "This recommendation has already been processed",
    "ALREADY_APPLIED": "This recommendation has already been applied",
    "ALREADY_APPROVED": "This recommendation has already been approved",
    "ALREADY_REJECTED": "This recommendation has already been rejected",
    "APPLY_IN_PROGRESS": "This recommendation is already being applied. Refresh in a moment to see the result.",
    "APPLY_CONFLICT": (
        "Your store has the new price, but this recommendation was changed while it was being applied. "
        "Refresh to see where it stands."
    ),
    VARIANT_PRICES_DIFFER: VARIANT_PRICES_DIFFER_MESSAGE,
    VARIANT_PRICE_UNKNOWN: VARIANT_PRICE_UNKNOWN_MESSAGE,
    "RECOMMENDATION_EXPIRED": _EXPIRED,
    "EXPIRED": _EXPIRED,
    "NO_ACTIVE_INTEGRATION_LINK": _NOT_LINKED,
    "PRODUCT_NOT_LINKED": _NOT_LINKED,
    "INTEGRATION_NOT_FOUND": "No store connected. Go to Integrations to connect your store.",
    INTEGRATION_NOT_ACTIVE: INTEGRATION_NOT_ACTIVE_MESSAGE,
    # Shown only when the service gives no message (see SERVICE_MESSAGE_CODES).
    "OUT_OF_BOUNDS": (
        "The recommended price is outside this product's current min/max price bounds. "
        "Generate a new recommendation or adjust the bounds."
    ),
    # The merchant's own max_auto_changes_per_day setting, which holds back automatic applies only
    # (review F2, 2026-12-16): the merchant's approvals are never refused by it.
    "DAILY_LIMIT_REACHED": (
        "Today's limit of automatic price changes has been reached. You can still approve this change yourself."
    ),
    "RATE_LIMIT": "Too many requests. Please wait a moment.",
    STORE_RATE_LIMITED: STORE_RATE_LIMITED_MESSAGE,
    "PLATFORM_PUSH_FAILED": _PUSH_FAILED,
    "PRICE_PUSH_FAILED": _PUSH_FAILED,
    "ALL_PLATFORMS_FAILED": _PUSH_FAILED,
    "EXCEPTION": _PUSH_FAILED,
    METADATA_FLUSH_FAILED: METADATA_FLUSH_FAILED_MESSAGE,
    "STORE_ERROR": "Your store returned an error. Please check your store connection.",
    "CREDENTIALS_INVALID_RECONNECT_REQUIRED": (
        "ActualPrice can't use the saved credentials of your store. Reconnect your store under Integrations."
    ),
    "UNAUTHORIZED": _NOT_YOURS,
    "NOT_OWNER": _NOT_YOURS,
    # An automatic apply that ended with an exception other than ApprovalError (2026-12-23: the note
    # and the list named the exception's type).
    "UNEXPECTED_ERROR": (
        "ActualPrice could not apply this price because of an error on its side. Review it and approve it yourself."
    ),
}

# The failures list's text for UNEXPECTED_ERROR when the recommendation is not known to be PENDING
# after the error (2026-12-23): the store may have the price (the commit that records it failed, for
# one), and nobody can approve the recommendation while the apply's claim stands. Never a note:
# those are for PENDING recommendations.
STORE_MAY_HAVE_THE_PRICE_MESSAGE = (
    "ActualPrice had an error on its side while it applied this price. "
    "Your store may already have the new price: check it there before you change it again."
)

# The codes whose service message is shown as it is (see the module docstring).
SERVICE_MESSAGE_CODES = frozenset({"OUT_OF_BOUNDS"})


def approval_error_message(error_code: str | None, message: str | None = None) -> str:
    """
    What the merchant is told for an ApprovalError with `error_code` and `message` (its own):
    `message` for SERVICE_MESSAGE_CODES (when it has one), else the code's text in
    APPROVAL_ERROR_MESSAGES, else GENERIC_MESSAGE. `message` too when it is that text followed by
    the stores that took the price (ecommerce_push_service.name_stores_that_took_the_price).
    """
    if error_code in SERVICE_MESSAGE_CODES and message:
        return message
    text = APPROVAL_ERROR_MESSAGES.get(error_code or "", GENERIC_MESSAGE)
    return message if message and message.startswith(f"{text} {STORES_WITH_THE_NEW_PRICE} ") else text
