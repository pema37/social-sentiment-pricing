# backend/api/v1/routes/payments/webhook.py

"""
MNEE Webhook Endpoints

Receives MNEE's reports of BSV transfers. It confirms no payment (BUG-337).

FIX (2026-12-11): MNEE payments on BSV are refused everywhere (services/payment/bsv_service.py),
and a report here is refused the same way. The route took the amount in the report as paid,
checked the report's signature only when MNEE_WEBHOOK_SECRET is set (it is empty by default),
matched any pending payment, whatever its network, by the 8 characters of its memo, and then
failed on the Payment model (it set the read-only `transaction_hash` and read SQLAlchemy's
`metadata`): every report for a pending payment answered 500 and confirmed nothing. Now a
report for an SSP payment answers BSV_PAYMENTS_UNAVAILABLE and changes nothing.

Confirming payments from reports again needs: a valid signature always (refused when no
secret is configured), the report's `to_address` equal to SSP_MNEE_WALLET_ADDRESS, a payment
whose own network is "bsv", a lookup by the whole payment id, the MNEE amount the transfer
moved as MNEE's records state it, and the Payment fields the model has (`txid`,
`metadata_json`).
"""

import hashlib
import hmac
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel

from core.config import settings
from services.payment.bsv_service import BSV_PAYMENTS_UNAVAILABLE

logger = logging.getLogger(__name__)

router = APIRouter(tags=["webhooks"])


# =============================================================================
# SCHEMAS
# =============================================================================


class MneeWebhookPayload(BaseModel):
    """MNEE webhook payload."""

    transaction_id: str
    from_address: str
    to_address: str
    amount: str
    amount_raw: int
    memo: str | None = None
    block_height: int | None = None
    confirmations: int = 0


class WebhookResponse(BaseModel):
    """Webhook response."""

    success: bool
    message: str


# =============================================================================
# HELPERS
# =============================================================================


def verify_webhook_signature(payload: bytes, signature: str) -> bool:
    """
    Verify MNEE webhook signature.
    """
    secret = settings.MNEE_WEBHOOK_SECRET
    if not secret:
        # No secret configured, skip verification in development
        return True

    expected = hmac.new(
        secret.encode(),
        payload,
        hashlib.sha256,
    ).hexdigest()

    return hmac.compare_digest(expected, signature)


# =============================================================================
# ENDPOINTS
# =============================================================================


@router.post("/webhook/mnee", response_model=WebhookResponse)
async def mnee_webhook(request: Request):
    """
    Handle MNEE payment webhooks: check the signature and the payload, then confirm nothing
    (BUG-337, see the module docstring).
    """
    # Get raw body for signature verification
    body = await request.body()

    # Verify signature if configured
    signature = request.headers.get("X-MNEE-Signature", "")
    if settings.MNEE_WEBHOOK_SECRET and not verify_webhook_signature(body, signature):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature",
        )

    # Parse payload
    try:
        payload = MneeWebhookPayload.model_validate_json(body)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid payload: {e!s}",
        ) from e

    # Payments are found by their memo (format: SSP-{payment_id_prefix})
    if not payload.memo or not payload.memo.startswith("SSP-"):
        # Not our payment, ignore
        return WebhookResponse(success=True, message="Ignored: not SSP payment")

    # A BSV transfer: no payment is confirmed from it, and nothing is changed.
    logger.warning("Refused an MNEE webhook report for an SSP payment: BSV-network payments are not accepted (BUG-337)")
    return WebhookResponse(success=False, message=BSV_PAYMENTS_UNAVAILABLE)


@router.get("/webhook/mnee/test")
async def test_webhook():
    """
    Test endpoint to verify webhook is reachable.
    """
    return {
        "status": "ok",
        "message": "MNEE webhook endpoint is active",
        "timestamp": datetime.now(UTC).isoformat(),
    }
