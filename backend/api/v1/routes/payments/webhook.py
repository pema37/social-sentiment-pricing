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

Confirming payments from reports again needs: the report's `to_address` equal to
SSP_MNEE_WALLET_ADDRESS, a payment whose own network is "bsv", a lookup by the whole payment id,
the MNEE amount the transfer moved as MNEE's records state it, and the Payment fields the model
has (`txid`, `metadata_json`).

FIX (2026-12-21, round 3b small-b): an unreadable payload was answered "Invalid payload: <the
validation error's text>", which quotes the payload back. The answer is "Invalid payload" and the
log names the error's type.

FIX (2026-12-23): while MNEE_WEBHOOK_SECRET is empty (the default) every report is refused with 503
WEBHOOK_NOT_AVAILABLE; it was read without a signature.
"""

import hashlib
import hmac
import logging
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from core.config import settings
from core.rate_limit import limiter
from services.payment.bsv_service import BSV_PAYMENTS_UNAVAILABLE

logger = logging.getLogger(__name__)

router = APIRouter(tags=["webhooks"])

WEBHOOK_NOT_AVAILABLE = "The MNEE webhook is not available."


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
    Verify MNEE webhook signature. Only with a secret: anybody can sign with an empty one.
    """
    expected = hmac.new(
        settings.MNEE_WEBHOOK_SECRET.encode(),
        payload,
        hashlib.sha256,
    ).hexdigest()

    # As bytes: compare_digest raises on text that is not ASCII, and the header can hold any.
    return hmac.compare_digest(expected.encode(), signature.encode())


# =============================================================================
# ENDPOINTS
# =============================================================================


@router.post("/webhook/mnee", response_model=WebhookResponse)
@limiter.exempt  # the payment service decides when and how often it calls
async def mnee_webhook(request: Request):
    """
    Handle MNEE payment webhooks: check the signature and the payload, then confirm nothing
    (BUG-337, see the module docstring).
    """
    if not settings.MNEE_WEBHOOK_SECRET.strip():
        # Answered, not raised: anybody can call this route, and a raised 5xx is logged at ERROR
        # and reaches Sentry with the request's body (as in auth.py, forgot_password).
        logger.warning("Refused an MNEE webhook report: MNEE_WEBHOOK_SECRET is not set (answered 503)")
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, content={"detail": WEBHOOK_NOT_AVAILABLE})

    # Get raw body for signature verification
    body = await request.body()

    signature = request.headers.get("X-MNEE-Signature", "")
    if not verify_webhook_signature(body, signature):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature",
        )

    # Parse payload. A fixed answer (2026-12-21): pydantic's text quotes the payload back.
    try:
        payload = MneeWebhookPayload.model_validate_json(body)
    except Exception as e:
        logger.warning("Refused an MNEE webhook report: the payload is not valid (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payload",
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
