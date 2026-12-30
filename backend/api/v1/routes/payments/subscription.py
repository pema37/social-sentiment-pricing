"""
Subscription Routes

Thin HTTP layer that delegates all business logic to SubscriptionService.
Following single responsibility principle - routes only handle:
- Request parsing
- Authentication
- Response formatting
- HTTP error mapping

FIX (2026-12-21, round 3b small-b): POST /subscribe answered with the text of any ValueError of the
service (one named a setting) and, without an Etherscan key, made a payment request no transaction
could confirm. When payments cannot work (_payment_setting_faults), a paid plan answers 503
PAYMENTS_NOT_AVAILABLE and makes nothing. The refusals written for the merchant keep their texts
(MERCHANT_REFUSALS); any other answers UNKNOWN_PLAN, which does not echo the request.

FIX (2026-12-23, BUG-554): every payment request asks for an amount of its own, and only a transfer
of exactly that amount confirms it (services/payment/subscription_service.py). When no amount is
free, POST /subscribe answers 503 NO_PAYMENT_AMOUNT_FREE and makes nothing.

FIX (2026-12-29, BUG-1113): a plan that Shopify bills was changed here only. Its charge went on, for
a plan that was Free or next to one paid with MNEE, and when it ended, that plan ended with it. Such
a plan is not changed here while a store is known that may be billed for it (BILLED_BY_SHOPIFY).

FIX (2026-12-30, BUG-1114): GET /subscription says that Shopify bills the plan, and which plan is on
hold there. The pages named MNEE as its payment method, and showed a plan on hold as Free.
"""

import re
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from core.deps import get_current_user
from core.logging import get_logger
from core.rate_limit import WRITE_RATE_LIMIT, limiter
from db.session import get_session
from models.user import User
from schemas.payment import (
    ConfirmPaymentRequest,
    ConfirmPaymentResponse,
    PaymentHistoryResponse,
    PaymentInfo,
    PaymentRequest,
    PlanInfo,
    SubscribeRequest,
    SubscriptionInfo,
)
from schemas.shopify_billing import SHOPIFY_PLANS
from services.integration.shopify_billing import shopify_store_that_pays
from services.payment import PLANS, SubscriptionService, ethereum_payment_service
from services.payment.bsv_service import BSV_PAYMENTS_UNAVAILABLE
from services.payment.subscription_service import NO_PAYMENT_AMOUNT_FREE

logger = get_logger(__name__)

router = APIRouter(tags=["subscriptions"])

# 503 when payments cannot work at all (see the module docstring).
PAYMENTS_NOT_AVAILABLE = "Payments are not available right now. Please contact support."
# The service's refusals written for the merchant: fixed texts, answered as they are.
MERCHANT_REFUSALS = frozenset({"Free tier doesn't require payment", BSV_PAYMENTS_UNAVAILABLE})
PAID_TIERS = tuple(plan.tier for plan in PLANS if plan.price_monthly > 0)
# 400 for any other refusal (in practice a tier that is not a plan).
UNKNOWN_PLAN = f"Unknown plan. Choose one of: {', '.join(PAID_TIERS)}."
# 400 while a store that may be billed for the plan is known (shopify_store_that_pays). With a second
# store connected, that one's Shopify admin changes a plan whose store has uninstalled the app.
_IF_UNINSTALLED = (
    "If you have uninstalled ActualPrice there, use the Shopify admin of another connected store or, "
    "if there is none, delete the store under Integrations and try again here."
)
BILLED_BY_SHOPIFY = (
    "Shopify bills one of your stores for ActualPrice, so your plan was not changed here. "
    "To change it, open ActualPrice in that store's Shopify admin. " + _IF_UNINSTALLED
)
# The same for a plan that Shopify does not sell (SHOPIFY_PLANS).
NOT_SOLD_BY_SHOPIFY = (
    "Shopify bills one of your stores for ActualPrice, and this plan is not sold there. "
    "Change to Free in that store's Shopify admin first, then choose this plan here. " + _IF_UNINSTALLED
)
# When it is not: 400 to a paid plan, and the message with the change to Free.
DOWNGRADE_FIRST = (
    "Your plan was paid through a Shopify store that is no longer connected here. "
    "Downgrade to Free first, then choose the new plan."
)
FREE_AND_MAYBE_BILLED = (
    "Your plan is Free now. It was paid through a Shopify store that is no longer connected here. "
    "If ActualPrice is still installed in that store, Shopify goes on billing it. "
    "Uninstall ActualPrice there to end the charge."
)

# What GET /subscription says of the store that pays (shopify_store_that_pays).
_BILLED_THROUGH = {"known": "store", "unconnected": "unconnected_store"}

# An address the payments page can pay (viem's isAddress; it also checks the case of the letters).
_ETHEREUM_ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")


def _payment_setting_faults(service: SubscriptionService) -> dict[str, list[str]]:
    """Why no Ethereum payment can be made or confirmed: names of settings, never values ({}: it can)."""
    missing, invalid = [], []
    wallet, etherscan_key = service.eth_recipient or "", ethereum_payment_service.api_key or ""
    if not wallet.strip():
        missing.append("SSP_ETH_WALLET_ADDRESS")
    elif not _ETHEREUM_ADDRESS.fullmatch(wallet):  # a space or a line end around the address counts
        invalid.append("SSP_ETH_WALLET_ADDRESS")
    if not etherscan_key.strip():
        missing.append("ETHERSCAN_API_KEY")
    faults = {"missing_settings": missing, "invalid_settings": invalid}
    return {kind: names for kind, names in faults.items() if names}


# =============================================================================
# DEPENDENCY
# =============================================================================


def get_subscription_service(
    session: AsyncSession = Depends(get_session),
) -> SubscriptionService:
    """Dependency injection for subscription service."""
    return SubscriptionService(session)


# =============================================================================
# PLAN ENDPOINTS
# =============================================================================


@router.get("/plans", response_model=list[PlanInfo])
async def get_plans():
    """Get all available subscription plans."""
    return PLANS


# =============================================================================
# SUBSCRIPTION ENDPOINTS
# =============================================================================


@router.get("/subscription", response_model=SubscriptionInfo)
async def get_subscription(
    current_user: User = Depends(get_current_user),
    service: SubscriptionService = Depends(get_subscription_service),
    session: AsyncSession = Depends(get_session),
):
    """
    Get current user's subscription.

    `billed_through` says that Shopify bills the plan, so that the pages do not offer to change or pay
    for it here, where that is refused (BUG-1113). `on_hold_tier` names a plan that is on hold there.
    """
    plan = await service.get_user_subscription(current_user)
    paying_store = await shopify_store_that_pays(session, current_user.id)
    plan.billed_through = _BILLED_THROUGH.get(paying_store)
    if paying_store != "known":  # a plan on hold whose store is gone: any plan can be chosen here
        plan.on_hold_tier = None
    return plan


@router.post("/downgrade-to-free", response_model=SubscriptionInfo)
async def downgrade_to_free(
    current_user: User = Depends(get_current_user),
    service: SubscriptionService = Depends(get_subscription_service),
    session: AsyncSession = Depends(get_session),
):
    """
    Downgrade the current user's subscription to the free tier.

    This cancels any active paid subscription and moves them to free.
    No payment required.

    A plan that Shopify bills answers 400 BILLED_BY_SHOPIFY and stays. When the store that paid is no
    longer known here, the plan becomes Free with a `message`: Shopify may go on billing that store.
    """
    paying_store = await shopify_store_that_pays(session, current_user.id)
    if paying_store == "known":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=BILLED_BY_SHOPIFY)
    plan = await service.downgrade_to_free(current_user)
    if paying_store == "unconnected":
        plan.message = FREE_AND_MAYBE_BILLED
    return plan


@router.post("/subscribe", response_model=PaymentRequest)
@limiter.limit(WRITE_RATE_LIMIT)
async def subscribe(
    request: Request,
    data: SubscribeRequest,
    current_user: User = Depends(get_current_user),
    service: SubscriptionService = Depends(get_subscription_service),
    session: AsyncSession = Depends(get_session),
):
    """
    Create a subscription payment request.

    Returns payment details for the user to complete via MNEE on Ethereum: the
    recipient_address is SSP's Ethereum wallet (0x...), and the wallet must send exactly `amount`
    (the plan's price plus a few last digits that belong to this request alone, "29.00037").
    The network defaults to 'ethereum'.

    'bsv' answers 400 with BSV_PAYMENTS_UNAVAILABLE: no BSV payment could be verified
    (BUG-337, services/payment/bsv_service.py).

    A paid plan on Ethereum answers 503 PAYMENTS_NOT_AVAILABLE, and makes nothing, when payments
    are not configured. Configured or not, "free" answers 400 "Free tier doesn't require payment"
    and a tier that is not a plan 400 UNKNOWN_PLAN. 503 NO_PAYMENT_AMOUNT_FREE, which also makes
    nothing: no amount is free for the plan now, or the merchant made too many requests for it.

    While Shopify bills the merchant's plan, a paid plan answers 400 BILLED_BY_SHOPIFY (or
    NOT_SOLD_BY_SHOPIFY), and DOWNGRADE_FIRST when the store that paid is no longer known here.
    """
    paying_store = await shopify_store_that_pays(session, current_user.id) if data.tier in PAID_TIERS else None
    if paying_store == "known":
        refusal = BILLED_BY_SHOPIFY if data.tier in SHOPIFY_PLANS else NOT_SOLD_BY_SHOPIFY
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=refusal)
    if paying_store == "unconnected":
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=DOWNGRADE_FIRST)

    if data.network == "ethereum" and data.tier in PAID_TIERS:
        faults = _payment_setting_faults(service)
        if faults:
            logger.error("Payment request refused: payments are not configured", **faults)
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=PAYMENTS_NOT_AVAILABLE)

    try:
        payment_request, _ = await service.create_subscription_payment(
            user=current_user,
            tier=data.tier,
            billing_cycle=data.billing_cycle,
            network=data.network,  # FIXED: Pass network to service!
        )
        return payment_request
    except ValueError as e:
        detail = str(e)
        if detail == NO_PAYMENT_AMOUNT_FREE:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=NO_PAYMENT_AMOUNT_FREE) from e
        if detail not in MERCHANT_REFUSALS:
            logger.warning("Payment request refused", error_type=type(e).__name__)
            detail = UNKNOWN_PLAN
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=detail,
        ) from e


# =============================================================================
# PAYMENT ENDPOINTS
# =============================================================================


@router.get("/history", response_model=PaymentHistoryResponse)
async def get_payment_history(
    current_user: User = Depends(get_current_user),
    service: SubscriptionService = Depends(get_subscription_service),
    limit: int = Query(default=20, ge=1),
    offset: int = Query(default=0, ge=0, le=1_000_000),
):
    """Get user's payment history."""
    capped_limit = min(limit, 100)
    payments, total = await service.get_payment_history(
        user=current_user,
        limit=capped_limit,
        offset=offset,
    )
    return PaymentHistoryResponse(
        payments=payments,
        total=total,
        limit=capped_limit,
        offset=offset,
    )


@router.get("/{payment_id}", response_model=PaymentInfo)
async def get_payment(
    payment_id: str,
    current_user: User = Depends(get_current_user),
    service: SubscriptionService = Depends(get_subscription_service),
):
    """Get payment status."""
    try:
        payment_uuid = UUID(payment_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payment ID format",
        ) from exc

    payment = await service.get_payment(payment_uuid, current_user)

    if not payment:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Payment not found",
        )

    return payment


@router.post("/{payment_id}/confirm", response_model=ConfirmPaymentResponse)
@limiter.limit(WRITE_RATE_LIMIT)  # each asks Etherscan, whose quota all merchants' payments share
async def confirm_payment(
    request: Request,
    payment_id: str,
    data: ConfirmPaymentRequest,
    current_user: User = Depends(get_current_user),
    service: SubscriptionService = Depends(get_subscription_service),
):
    """
    Confirm a payment with transaction hash.
    Verifies the transaction on blockchain and activates subscription.

    Safe to repeat with the same transaction hash (SubscriptionService.confirm_payment). HTTP 200
    unless the payment is not the merchant's (404 "Payment not found"); in the body:
      * success true, payment_status "confirmed": the plan is active (subscription_tier/_status);
        also when the payment was confirmed earlier by the same transaction.
      * success false, payment_status "processing": the transaction cannot be checked yet ("Payment
        not confirmed yet. Try again in a few minutes."), or it is on Ethereum with too few
        confirmations ("... Ethereum needs about three minutes for that. ..."); confirm again
        later with it.
      * success false, payment_status "failed": the transaction it waited for cannot pay it, or
        Etherscan still did not show it 24 hours after the payment began to wait for it
        (message: why).
      * success false, payment_status unchanged ("pending", "processing", "failed", "confirmed", ...):
        nothing was changed, message: why (e.g. another amount than the payment's, which the
        message names; or a BSV transaction, BUG-337).
    """
    try:
        payment_uuid = UUID(payment_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payment ID format",
        ) from exc

    result = await service.confirm_payment(
        payment_id=payment_uuid,
        user=current_user,
        transaction_hash=data.transaction_hash,
        network=data.network,
    )

    # Only a payment that was not found has no id in the answer. (Choosing the 404 by the
    # message, as before 2026-12-11, also sent "Transaction not found or pending" there.)
    if not result.success and result.payment_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=result.message,
        )

    return result
