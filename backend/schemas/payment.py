"""
Payment Schemas

All request/response models for payment endpoints.
Separated from routes for maintainability and reusability.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

# =============================================================================
# PLAN SCHEMAS
# =============================================================================


class PlanInfo(BaseModel):
    """Subscription plan information."""

    tier: str
    name: str
    price_monthly: float
    price_yearly: float
    product_limit: int
    features: list[str]


class PlanListResponse(BaseModel):
    """List of available plans."""

    plans: list[PlanInfo]


# =============================================================================
# SUBSCRIPTION SCHEMAS
# =============================================================================


class SubscriptionInfo(BaseModel):
    """Current subscription information."""

    tier: str
    status: str
    current_period_start: datetime | None = None
    current_period_end: datetime | None = None
    product_limit: int
    products_used: int = 0
    message: str | None = Field(None, description="After a change to Free: what the merchant still has to do")
    billed_through: Literal["store", "unconnected_store"] | None = Field(
        None,
        description="Set when Shopify bills the plan: 'store' while a store of the merchant may be billed for it "
        "(only that store's Shopify admin changes the plan), 'unconnected_store' when it is no longer connected",
    )
    on_hold_tier: str | None = Field(
        None,
        description="The plan that Shopify has put on hold because a payment is outstanding. "
        "Until it goes through, tier is free",
    )


class SubscribeRequest(BaseModel):
    """Request to subscribe to a plan."""

    tier: str = Field(..., description="Subscription tier: starter, professional, enterprise")
    billing_cycle: str = Field(default="monthly", description="Billing cycle: monthly or yearly")
    # FIX (2026-12-11, auth-rv-6): the default was "bsv", which is always refused (BUG-337). "bsv"
    # stays accepted here so that it gets that refusal's explanation, not a validation error.
    network: Literal["ethereum", "bsv"] = Field(
        default="ethereum",
        description="Payment network: ethereum. 'bsv' is refused: MNEE payments on BSV are not accepted.",
    )


# =============================================================================
# PAYMENT SCHEMAS
# =============================================================================


class PaymentRequest(BaseModel):
    """Payment request details returned after initiating subscription."""

    payment_id: str
    amount: str
    amount_raw: int
    currency: str = "MNEE"
    recipient_address: str
    memo: str
    expires_at: datetime
    network: str = "ethereum"  # Which network this payment is for
    # The networks a payment can be made on: BSV is not accepted (BUG-337).
    network_options: list[str] = Field(default_factory=lambda: ["ethereum"])


class PaymentInfo(BaseModel):
    """Payment information for display."""

    id: str
    amount: str
    status: str
    payment_type: str
    created_at: datetime
    transaction_hash: str | None = None
    network: str | None = None


class PaymentHistoryResponse(BaseModel):
    """Paginated payment history."""

    payments: list[PaymentInfo]
    total: int
    limit: int
    offset: int


# =============================================================================
# PAYMENT CONFIRMATION SCHEMAS
# =============================================================================


class ConfirmPaymentRequest(BaseModel):
    """Request to confirm a payment with its transaction. Any other field (older pages send from_address) is ignored."""

    transaction_hash: str = Field(
        ..., description="Ethereum transaction hash: 0x followed by 64 hexadecimal characters (any case)"
    )
    network: str | None = Field(
        default=None,
        description="Network: ethereum. Omitted: the network the payment was requested on. 'bsv' is refused.",
    )


class ConfirmPaymentResponse(BaseModel):
    """Response after confirming payment."""

    success: bool
    message: str
    payment_id: str | None = None
    payment_status: str | None = None
    subscription_tier: str | None = None
    subscription_status: str | None = None
    verified_on_chain: bool = False


# =============================================================================
# BLOCKCHAIN VERIFICATION SCHEMAS
# =============================================================================


class TransactionVerification(BaseModel):
    """Result of blockchain transaction verification."""

    verified: bool
    transaction_hash: str
    network: str
    amount: str | None = None
    amount_raw: int | None = None
    from_address: str | None = None
    to_address: str | None = None
    memo: str | None = None
    confirmations: int = 0
    block_height: int | None = None
    timestamp: datetime | None = None
    error: str | None = None
    # Not verified, but not refused either: the transaction could not be checked yet (not shown
    # by the explorer yet, explorer unreachable). Checking it again later may verify it.
    retryable: bool = False


# =============================================================================
# ERROR SCHEMAS
# =============================================================================


class PaymentError(BaseModel):
    """Payment error response."""

    error: str
    code: str
    details: dict | None = None
