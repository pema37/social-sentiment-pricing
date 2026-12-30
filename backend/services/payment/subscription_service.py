"""
Subscription Service

Business logic for subscription management, plan changes, and payment processing.
Separated from routes for testability and reusability.
"""

import json
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import NamedTuple
from uuid import UUID, uuid4
from zlib import crc32

from sqlalchemy import func, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.config import settings
from models.payment import Payment
from models.product import Product
from models.subscription import TIER_LIMITS_STR, Subscription, SubscriptionStatus
from models.user import User
from schemas.payment import (
    ConfirmPaymentResponse,
    PaymentInfo,
    PaymentRequest,
    PlanInfo,
    SubscriptionInfo,
    TransactionVerification,
)
from services.payment.base import PaymentServiceFactory
from services.payment.bsv_service import BSV_PAYMENTS_UNAVAILABLE
from services.payment.eth_service import (
    ETH_REFUSALS,
    ETH_TX_HASH_INVALID,
    ETH_TX_NOT_FINAL_YET,
    ETH_TX_NOT_FOUND_YET,
    ETH_TX_WRONG_AMOUNT,
    normalize_transaction_hash,
)

logger = logging.getLogger(__name__)


# =============================================================================
# PLAN DEFINITIONS
# =============================================================================

PLANS = [
    PlanInfo(
        tier="free",
        name="Free",
        price_monthly=0,
        price_yearly=0,
        product_limit=5,
        features=[
            "Up to 5 products",
            "Basic sentiment analysis",
            "Daily price updates",
            "Email support",
        ],
    ),
    PlanInfo(
        tier="starter",
        name="Starter",
        price_monthly=29,
        price_yearly=290,
        product_limit=50,
        features=[
            "Up to 50 products",
            "Advanced sentiment analysis",
            "Hourly price updates",
            "Competitor tracking (3 competitors)",
            "Priority email support",
        ],
    ),
    PlanInfo(
        tier="professional",
        name="Professional",
        price_monthly=99,
        price_yearly=990,
        product_limit=500,
        features=[
            "Up to 500 products",
            "Real-time sentiment analysis",
            "Real-time price updates",
            "Competitor tracking (10 competitors)",
            "API access",
            "Dedicated support",
        ],
    ),
    PlanInfo(
        tier="enterprise",
        name="Enterprise",
        price_monthly=299,
        price_yearly=2990,
        product_limit=-1,
        features=[
            "Unlimited products",
            "Real-time sentiment analysis",
            "Real-time price updates",
            "Unlimited competitor tracking",
            "Full API access",
            "Custom integrations",
            "24/7 dedicated support",
            "SLA guarantee",
        ],
    ),
]

VALID_TIERS = ["free", "starter", "professional", "enterprise"]  # the lowest first

# The networks a payment request may name. BSV is refused (BUG-337): nothing here can show
# that a BSV transaction paid the plan's MNEE amount (services/payment/bsv_service.py).
ACCEPTED_NETWORKS = ["ethereum"]

# What ties a transfer to one payment request (BUG-554): the request asks for the plan's price plus
# a reference of 1 to MAX_REFERENCE price units (10**-5 MNEE, the unit of Payment.amount_raw), and a
# transfer pays it when it sends exactly that amount in the PAYMENT_WINDOW after the request.
MAX_REFERENCE = 999
PAYMENT_WINDOW = timedelta(hours=24)
# How far the clock of Ethereum's blocks and ours may differ.
PAYMENT_CLOCK_DIFFERENCE = timedelta(minutes=5)
# The requests one merchant can make for a price in that time: one account cannot take every amount.
MAX_REQUESTS_PER_MERCHANT = 20
NO_PAYMENT_AMOUNT_FREE = "No payment request can be made for this plan right now. Please try again later."
# The advisory lock that lets one payment request at a time look for the amounts in use.
_PAYMENT_REQUEST_LOCK = crc32(b"mnee-payment-request") & 0x7FFFFFFF

# How long a payment waits for its transaction (auth-rv-3), from the first confirmation that could
# not check it ("awaiting_since" in its metadata): past it, Etherscan's answer that it does not
# know the transaction marks the payment failed. (Before 2026-12-14 it counted from the payment
# request, and any answer that did not verify the transaction failed the payment.)
PAYMENT_VERIFICATION_WINDOW = timedelta(hours=24)
# How often a payment is confirmed again by itself once it has waited longer than that. Only an
# outage or a fault of ours keeps it waiting then, and every try logs an error.
OVERDUE_PAYMENT_RETRY = timedelta(hours=6)

# The confirmation's answers (fixed texts: nothing an explorer or an exception says is passed on).
PAYMENT_NOT_CONFIRMED_YET = "Payment not confirmed yet. Try again in a few minutes."
PAYMENT_NOT_VERIFIED_IN_TIME = (
    "The transaction was not found on Ethereum within 24 hours, so this payment is marked failed. "
    "If you sent MNEE for it, contact support with the transaction hash."
)
PAYMENT_ALREADY_CONFIRMED_WITH_IT = "This payment is already confirmed with this transaction."
PAYMENT_TRANSACTION_ALREADY_USED = "This transaction has already been used to confirm another payment."
PAYMENT_WAITS_FOR_ANOTHER_TRANSACTION = (
    "This payment waits for another transaction, and this one cannot be checked yet. Try again in a few minutes."
)
PAYMENT_WRONG_AMOUNT = (
    "This payment asks for exactly {amount} MNEE, and the transaction sends another amount. "
    "If you sent MNEE for it, contact support with the transaction hash."
)
PAYMENT_TRANSACTION_NOT_IN_TIME = (
    "This payment can only be paid in the 24 hours after its request, and the transaction was made at another time. "
    "If you sent MNEE for it, contact support with the transaction hash."
)
PAYMENT_NETWORK_NOT_ACCEPTED = "Payments are accepted on Ethereum only."
PAYMENT_TRANSACTION_REFUSED = "The transaction does not pay this payment."


def _network_name(network: object) -> str | None:
    """A network as named in a request or a payment's metadata, lower-cased; None when not named."""
    if not isinstance(network, str):
        return None
    return network.strip().lower() or None


def _is_bsv(network: object) -> bool:
    return _network_name(network) == "bsv"


def _amount_text(amount_raw: int) -> str:
    """Price units (10**-5 MNEE) as MNEE, with all five decimals: 2,900,037 is "29.00037"."""
    return f"{amount_raw // 100_000}.{amount_raw % 100_000:05d}"


def _utc_moment(value: object) -> datetime | None:
    """`value` (a datetime, or one in ISO 8601 text) as an aware UTC datetime; None if it is neither."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


class WaitingPayment(NamedTuple):
    """A "processing" payment and the transaction it waits for."""

    id: UUID
    user_id: UUID
    transaction_hash: str


class SubscriptionService:
    """
    Service for managing subscriptions and payments.

    Handles:
    - Creating payment requests
    - Verifying blockchain payments
    - Activating/upgrading subscriptions
    - Subscription status queries
    """

    def __init__(self, session: AsyncSession):
        self.session = session
        # BSV wallet address — from centralized config, no hardcoded fallback
        self.recipient_address = settings.SSP_MNEE_WALLET_ADDRESS
        # Ethereum wallet address — from centralized config
        self.eth_recipient = settings.SSP_ETH_WALLET_ADDRESS

    # =========================================================================
    # DOWNGRADE TO FREE
    # =========================================================================

    async def downgrade_to_free(self, user: User) -> SubscriptionInfo:
        """
        Downgrade a user's subscription to the free tier.

        This cancels any active paid subscription and moves them to free.

        Args:
            user: The user to downgrade

        Returns:
            Updated subscription info
        """
        # Find existing subscription
        result = await self.session.execute(select(Subscription).where(Subscription.user_id == user.id))
        subscription = result.scalar_one_or_none()

        if subscription:
            # Check if already on free
            if subscription.tier == "free":
                logger.info(f"User {user.id} already on free tier")
                return SubscriptionInfo(
                    tier="free",
                    status="active",
                    current_period_start=subscription.current_period_start,
                    current_period_end=subscription.current_period_end,
                    product_limit=self.get_product_limit("free"),
                    products_used=await self._products_used(user.id),
                )

            # Downgrade to free
            old_tier = subscription.tier
            subscription.tier = "free"
            subscription.status = "active"
            subscription.monthly_price = "0.00"
            self._forget_shopify_charge(subscription)
            subscription.cancel_at_period_end = False
            subscription.cancelled_at = datetime.now(UTC)
            subscription.updated_at = datetime.now(UTC)
            # Keep period dates for record but they no longer matter for free

            self.session.add(subscription)
            await self.session.commit()
            await self.session.refresh(subscription)

            logger.info(f"User {user.id} downgraded from {old_tier} to free")

            return SubscriptionInfo(
                tier="free",
                status="active",
                current_period_start=subscription.current_period_start,
                current_period_end=subscription.current_period_end,
                product_limit=self.get_product_limit("free"),
                products_used=await self._products_used(user.id),
            )
        else:
            # No subscription exists, create a free one
            subscription = Subscription(
                user_id=user.id,
                tier="free",
                status="active",
                monthly_price="0.00",
            )
            self.session.add(subscription)
            await self.session.commit()
            await self.session.refresh(subscription)

            logger.info(f"Created free subscription for user {user.id}")

            return SubscriptionInfo(
                tier="free",
                status="active",
                current_period_start=None,
                current_period_end=None,
                product_limit=self.get_product_limit("free"),
                products_used=await self._products_used(user.id),
            )

    # =========================================================================
    # PLANS
    # =========================================================================

    def get_all_plans(self) -> list[PlanInfo]:
        """Get all available subscription plans."""
        return PLANS

    def get_plan(self, tier: str) -> PlanInfo | None:
        """Get a specific plan by tier."""
        return next((p for p in PLANS if p.tier == tier), None)

    def get_product_limit(self, tier: str) -> int:
        """Get product limit for a tier."""
        tier_config = TIER_LIMITS_STR.get(tier, TIER_LIMITS_STR["free"])
        return tier_config.get("products", 5)

    async def _products_used(self, user_id: UUID) -> int:
        """All products of the merchant, as the dashboard counts them (no route enforces the limit)."""
        result = await self.session.execute(select(func.count(Product.id)).where(Product.user_id == user_id))
        return result.scalar_one()

    # =========================================================================
    # SUBSCRIPTION QUERIES
    # =========================================================================

    async def get_user_subscription(self, user: User) -> SubscriptionInfo:
        """
        Get current subscription for a user: the free plan without an active one. When Shopify has put
        a paid plan on hold, on_hold_tier names it (BUG-1114).
        """
        result = await self.session.execute(select(Subscription).where(Subscription.user_id == user.id))
        subscription = result.scalar_one_or_none()

        if not subscription or subscription.status != SubscriptionStatus.ACTIVE:
            on_hold = subscription is not None and subscription.status == SubscriptionStatus.FROZEN
            return SubscriptionInfo(
                tier="free",
                status="active",
                current_period_start=None,
                current_period_end=None,
                product_limit=self.get_product_limit("free"),
                products_used=await self._products_used(user.id),
                on_hold_tier=subscription.tier if on_hold and subscription.tier != "free" else None,
            )

        return SubscriptionInfo(
            tier=subscription.tier,
            status=subscription.status,
            current_period_start=subscription.current_period_start,
            current_period_end=subscription.current_period_end,
            product_limit=self.get_product_limit(subscription.tier),
            products_used=await self._products_used(user.id),
        )

    # =========================================================================
    # PAYMENT CREATION
    # =========================================================================

    async def _find_pending_payment(self, user_id: UUID, tier: str, billing_cycle: str, network: str) -> Payment | None:
        """Return an existing pending payment for the same params created in the last hour."""
        cutoff = datetime.now(UTC) - timedelta(hours=1)
        stmt = select(Payment).where(
            Payment.user_id == user_id,
            Payment.status == "pending",
            Payment.payment_type == "subscription",
            Payment.created_at >= cutoff,
        )
        result = await self.session.execute(stmt)
        for payment in result.scalars().all():
            meta = payment.get_metadata() or {}
            if (
                meta.get("tier") == tier
                and meta.get("billing_cycle") == billing_cycle
                and meta.get("network") == network
            ):
                return payment
        return None

    async def _amount_of_its_own(self, price_raw: int, user_id: UUID) -> int:
        """
        What a new request of `user_id` asks for: the price plus a reference that no request of the
        last PAYMENT_WINDOW has, whatever its status and whoever made it. PAYMENT_CLOCK_DIFFERENCE
        longer than that, because a transfer may come that much before its request: none can pay two
        requests of one amount. Needs _PAYMENT_REQUEST_LOCK until the request is stored.
        """
        amounts = range(price_raw + 1, price_raw + MAX_REFERENCE + 1)
        result = await self.session.execute(
            select(Payment.amount_raw, Payment.user_id).where(
                Payment.amount_raw.between(amounts[0], amounts[-1]),
                Payment.created_at >= datetime.now(UTC) - PAYMENT_WINDOW - PAYMENT_CLOCK_DIFFERENCE,
            )
        )
        recent = result.all()
        in_use = {amount_raw for amount_raw, _ in recent}
        free = [amount_raw for amount_raw in amounts if amount_raw not in in_use]
        own_requests = sum(owner == user_id for _, owner in recent)
        if not free or own_requests >= MAX_REQUESTS_PER_MERCHANT:
            logger.warning(
                "No payment amount for user %s: %s free, %s requests of their own", user_id, len(free), own_requests
            )
            raise ValueError(NO_PAYMENT_AMOUNT_FREE)
        return secrets.choice(free)

    @staticmethod
    def _payment_request(payment: Payment, network: str, recipient_address: str) -> PaymentRequest:
        """What the merchant is asked to send: the amount stored with the payment, never the plan's price."""
        payment_id = str(payment.id)
        return PaymentRequest(
            payment_id=payment_id,
            amount=_amount_text(payment.amount_raw),
            amount_raw=payment.amount_raw,
            currency="MNEE",
            recipient_address=recipient_address,
            memo=f"SSP-{payment_id[:8]}",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            network=network,
            network_options=list(ACCEPTED_NETWORKS),
        )

    def _get_recipient_for_network(self, network: str) -> str:
        """
        Get the correct recipient wallet address for the payment network.

        Args:
            network: 'ethereum' or 'bsv'

        Returns:
            Wallet address for that network

        Raises:
            ValueError: If network wallet is not configured
        """
        if network == "ethereum":
            if not self.eth_recipient:
                raise ValueError(
                    "Ethereum payments not configured. Please set SSP_ETH_WALLET_ADDRESS environment variable."
                )
            return self.eth_recipient
        else:  # bsv
            return self.recipient_address

    async def create_subscription_payment(
        self,
        user: User,
        tier: str,
        billing_cycle: str = "monthly",
        network: str = "ethereum",
    ) -> tuple[PaymentRequest, Payment]:
        """
        Create a payment request for a subscription.

        Args:
            user: The user subscribing
            tier: Subscription tier
            billing_cycle: 'monthly' or 'yearly'
            network: Payment network - 'ethereum' (the default; 'bsv' is refused, BUG-337)

        Returns the payment request details and the Payment record. The request asks for an amount
        of its own (_amount_of_its_own); one of the last hour for the same plan is handed out again.
        """
        # Validate tier
        if tier not in VALID_TIERS:
            raise ValueError(f"Invalid tier: {tier}. Must be one of: {VALID_TIERS}")

        if tier == "free":
            raise ValueError("Free tier doesn't require payment")

        # BUG-337: a BSV payment could never be verified; no request is made for one (and a
        # pending BSV request from before is not handed out again by the lookup below).
        if _is_bsv(network):
            raise ValueError(BSV_PAYMENTS_UNAVAILABLE)

        # Validate network
        if network not in ACCEPTED_NETWORKS:
            raise ValueError(f"Invalid network: {network}. Must be one of: {ACCEPTED_NETWORKS}")

        # Get correct recipient address for the network
        recipient_address = self._get_recipient_for_network(network)

        # Get plan pricing
        plan = self.get_plan(tier)
        if not plan:
            raise ValueError(f"Plan not found: {tier}")

        # Calculate amount
        if billing_cycle == "yearly":
            amount = plan.price_yearly
        else:
            amount = plan.price_monthly

        # MNEE uses 5 decimal places (1 MNEE = $1)
        price_raw = int(amount * 100000)

        # One request at a time from here until this transaction ends: two made at the same moment
        # could choose the same amount, and a double click could make two requests.
        await self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _PAYMENT_REQUEST_LOCK})

        # Idempotency: return existing pending payment if one was created recently
        existing = await self._find_pending_payment(user.id, tier, billing_cycle, network)
        if existing:
            logger.info(f"Returning existing pending payment {existing.id} for user {user.id}")
            return self._payment_request(existing, network, recipient_address), existing

        # Create payment record
        amount_raw = await self._amount_of_its_own(price_raw, user.id)
        payment = Payment(
            id=uuid4(),
            user_id=user.id,
            amount=_amount_text(amount_raw),
            amount_raw=amount_raw,
            payment_type="subscription",
            status="pending",
            metadata_json=json.dumps(
                {
                    "tier": tier,
                    "billing_cycle": billing_cycle,
                    "network": network,  # Store network for verification
                }
            ),
        )
        self.session.add(payment)
        await self.session.commit()
        await self.session.refresh(payment)

        logger.info(
            f"Created {network} payment for user {user.id}: "
            f"tier={tier}, amount={payment.amount}, recipient={recipient_address[:16]}..."
        )

        return self._payment_request(payment, network, recipient_address), payment

    # =========================================================================
    # PAYMENT VERIFICATION
    # =========================================================================

    async def confirm_payment(
        self,
        payment_id: UUID,
        user: User,
        transaction_hash: str,
        network: str | None = None,
    ) -> ConfirmPaymentResponse:
        """
        Confirm a payment with the transaction that paid it, and activate its plan.

        A transaction pays the payment when it sends SSP exactly the payment's amount, in a block
        made in the PAYMENT_WINDOW after the request (PAYMENT_CLOCK_DIFFERENCE before it is close
        enough), and has REQUIRED_CONFIRMATIONS. No other request of that time asks for the amount
        (BUG-554): another merchant's transaction, which is public, confirms nothing. When the
        merchant confirms does not matter.

        A confirmation can be repeated (auth-rv-3). The payment row is locked (SELECT ... FOR
        UPDATE) while the payment is checked and while the outcome is stored, but not while
        Etherscan is asked in between (BUG-727). The payment is checked again after that, so its
        plan is activated once. The answers (payment_status is the payment's status afterwards):
          * success, "confirmed": the transaction pays the plan; the plan is active. Also the
            answer (PAYMENT_ALREADY_CONFIRMED_WITH_IT) to a payment confirmed earlier by the same
            transaction: an answer that was lost can be asked for again.
          * "processing", PAYMENT_NOT_CONFIRMED_YET: the transaction cannot be checked yet (not
            shown by Etherscan yet, Etherscan unreachable or refusing, no verifier configured), or
            ETH_TX_NOT_FINAL_YET: it has too few confirmations. It is recorded in the payment's
            metadata ("transaction_hash", and "awaiting_since": when the payment began to wait
            for it); confirm again later with the same hash.
          * "failed", PAYMENT_NOT_VERIFIED_IN_TIME: Etherscan still does not know the transaction
            24 hours (PAYMENT_VERIFICATION_WINDOW) after the payment began to wait for it. Only
            that answer ends the wait: an outage or a fault of ours says nothing about it.
          * "failed", the refusal: the transaction a "processing" payment waited for cannot pay it.
          * the status unchanged, a fixed refusal: a transaction that cannot pay a "pending" or
            "failed" payment or has confirmed another one, a hash that is malformed, a network other than
            Ethereum (BSV: BUG-337).
        A "processing" payment takes another transaction than the one it waits for as soon as that
        one is on Ethereum and pays it: a wallet that speeds a transfer up sends it under a new
        hash, and the old one never arrives. Any other changes nothing, and the payment waits on.
        So does a "failed" one: its merchant may have paid with a transaction it never waited for.
        `network` omitted: the network the payment was requested on. The txid column holds a
        transaction only once it has confirmed the payment (the unique index then refuses it for
        any other payment).
        """
        checked = await self._payment_it_may_pay(payment_id, user, transaction_hash, network)
        if isinstance(checked, ConfirmPaymentResponse):
            return checked
        payment, _, tx_hash = checked

        # Etherscan is asked up to three times, and can take 30 seconds each time. This request holds
        # neither the lock nor a database connection meanwhile (BUG-727), so the payment can change.
        await self.session.commit()
        asked_at = datetime.now(UTC)
        verification = await self._verify_blockchain_payment(
            transaction_hash=tx_hash,
            network="ethereum",
            expected_amount=payment.amount_raw,
            expected_memo=f"SSP-{str(payment.id)[:8]}",
        )
        checked = await self._payment_it_may_pay(payment_id, user, transaction_hash, network)
        if isinstance(checked, ConfirmPaymentResponse):
            return checked
        payment, metadata, _ = checked

        # Checked before its confirmations: a transaction made at another time never pays this one.
        made, requested = verification.timestamp, payment.created_at
        if made is not None and not requested - PAYMENT_CLOCK_DIFFERENCE <= made <= requested + PAYMENT_WINDOW:
            return await self._refuse(payment, metadata, tx_hash, PAYMENT_TRANSACTION_NOT_IN_TIME)

        if verification.verified and made is not None:
            return await self._confirm(payment, user, metadata, tx_hash, verification)

        if getattr(verification, "retryable", False) is True:
            # ETH_TX_NOT_FINAL_YET: it is on Ethereum and sends the right amount.
            if verification.error != ETH_TX_NOT_FINAL_YET:
                if payment.status == "failed":
                    return self._unchanged(payment, PAYMENT_NOT_CONFIRMED_YET)
                if self._waits_for_another(payment, metadata, tx_hash):
                    return self._unchanged(payment, PAYMENT_WAITS_FOR_ANOTHER_TRANSACTION)
            return await self._not_checked_yet(payment, metadata, tx_hash, verification, asked_at)

        reason = verification.error if verification.error in ETH_REFUSALS else PAYMENT_TRANSACTION_REFUSED
        if reason == ETH_TX_WRONG_AMOUNT:
            reason = PAYMENT_WRONG_AMOUNT.format(amount=_amount_text(payment.amount_raw))
        return await self._refuse(payment, metadata, tx_hash, reason)

    async def waiting_payments(self) -> list[WaitingPayment]:
        """
        The payments to confirm again now (BUG-549, workers/tasks/payment_tasks.py): each "processing"
        one that waits for an Ethereum transaction. The one asked for longest ago comes first, so that
        a run that stops early leaves out others than the run before. One that has waited longer than
        PAYMENT_VERIFICATION_WINDOW comes back OVERDUE_PAYMENT_RETRY after its last try.
        """
        rows = await self.session.execute(
            select(
                Payment.id,
                Payment.user_id,
                Payment.status,
                Payment.txid,
                Payment.metadata_json,
                Payment.created_at,
                Payment.updated_at,
            )
            .where(Payment.status == "processing")
            .order_by(Payment.updated_at)
        )
        now, waiting = datetime.now(UTC), []
        for row in rows:
            metadata = self._get_payment_metadata(row)
            tx_hash = self._awaited_transaction(row, metadata)
            if tx_hash is None or self._network_refusal(None, metadata.get("network")):
                continue  # nothing to ask for, or a BSV payment (BUG-337)
            overdue = now >= self._awaiting_since(row, metadata) + PAYMENT_VERIFICATION_WINDOW
            if overdue and now < _utc_moment(row.updated_at) + OVERDUE_PAYMENT_RETRY:
                continue
            waiting.append(WaitingPayment(row.id, row.user_id, tx_hash))
        return waiting

    # -------------------------------------------------------------------------
    # The outcomes of a confirmation
    # -------------------------------------------------------------------------

    async def _confirm(
        self,
        payment: Payment,
        user: User,
        metadata: dict,
        tx_hash: str,
        verification: TransactionVerification,
    ) -> ConfirmPaymentResponse:
        """The transaction pays the payment: confirm it and activate its plan."""
        tier = metadata.get("tier", "starter")
        billing_cycle = metadata.get("billing_cycle", "monthly")

        now = datetime.now(UTC)
        payment.status = "confirmed"
        payment.txid = tx_hash
        payment.confirmed_at = now
        payment.updated_at = now
        payment.from_address = verification.from_address
        payment.error_message = None

        subscription = await self._activate_subscription(
            user=user,
            tier=tier,
            billing_cycle=billing_cycle,
            payment=payment,
        )
        await self.session.commit()

        return ConfirmPaymentResponse(
            success=True,
            message=f"Payment confirmed! Your {subscription.tier.title()} subscription is now active.",
            payment_id=str(payment.id),
            payment_status="confirmed",
            subscription_tier=subscription.tier,
            subscription_status=subscription.status,
            verified_on_chain=True,
        )

    async def _already_confirmed(self, payment: Payment) -> ConfirmPaymentResponse:
        """The payment was confirmed by this transaction before: the same answer, nothing changes."""
        subscription = None
        if payment.subscription_id is not None:
            subscription = await self.session.get(Subscription, payment.subscription_id)
        return ConfirmPaymentResponse(
            success=True,
            message=PAYMENT_ALREADY_CONFIRMED_WITH_IT,
            payment_id=str(payment.id),
            payment_status="confirmed",
            subscription_tier=subscription.tier if subscription else None,
            subscription_status=subscription.status if subscription else None,
            verified_on_chain=True,
        )

    async def _not_checked_yet(
        self,
        payment: Payment,
        metadata: dict,
        tx_hash: str,
        verification: TransactionVerification,
        asked_at: datetime,
    ) -> ConfirmPaymentResponse:
        """
        The transaction could not be checked, or is not final yet: the payment waits for it
        ("processing"). The wait ends 24 hours after it began only on Etherscan's answer that it
        does not know the transaction. An outage, a rate limit or a fault of ours (no Etherscan
        key, no verifier) says nothing about the transaction: the payment goes on waiting, and
        past 24 hours that is logged as an error.
        """
        since = self._awaiting_since(payment, metadata)
        # An answer can be slow. One asked for within the 24 hours, or before the last answer was
        # stored, does not end the wait: the transaction may have been found since.
        overdue = since is not None and asked_at >= max(
            since + PAYMENT_VERIFICATION_WINDOW, _utc_moment(payment.updated_at)
        )
        if overdue and verification.error == ETH_TX_NOT_FOUND_YET:
            return await self._fail(payment, metadata, tx_hash, PAYMENT_NOT_VERIFIED_IN_TIME)
        if overdue:
            logger.error(
                "Payment %s has waited more than 24 hours for transaction %s, which still cannot be checked: %s",
                payment.id,
                tx_hash,
                verification.error,
            )
        else:
            logger.info("Payment %s: transaction %s not checked yet (%s)", payment.id, tx_hash, verification.error)
        message = ETH_TX_NOT_FINAL_YET if verification.error == ETH_TX_NOT_FINAL_YET else PAYMENT_NOT_CONFIRMED_YET
        return await self._await_verification(payment, metadata, tx_hash, since, message)

    async def _await_verification(
        self, payment: Payment, metadata: dict, tx_hash: str, since: datetime | None, message: str
    ) -> ConfirmPaymentResponse:
        """The payment waits for the transaction ("processing"), since `since` (None: from now on)."""
        now = datetime.now(UTC)
        metadata["awaiting_since"] = (since or now).isoformat()
        self._record_transaction(payment, metadata, tx_hash)
        payment.status = "processing"
        payment.error_message = None
        payment.updated_at = now
        self.session.add(payment)
        await self.session.commit()

        return ConfirmPaymentResponse(
            success=False,
            message=message,
            payment_id=str(payment.id),
            payment_status="processing",
            verified_on_chain=False,
        )

    async def _held_elsewhere(
        self, payment: Payment, user: User, metadata: dict, tx_hash: str, holder
    ) -> ConfirmPaymentResponse:
        """
        Another payment (`holder`) has the transaction in its txid column, so it cannot pay this
        one. A transaction hash is public: when the other payment is another merchant's, the error
        log names both payments for support.
        """
        if str(holder.user_id) != str(user.id):
            logger.error(
                "Transaction %s was sent to confirm payment %s, but payment %s of another merchant holds it (%s)",
                tx_hash,
                payment.id,
                holder.id,
                holder.status,
            )
        else:
            logger.info(
                "Transaction %s was sent to confirm payment %s, but payment %s holds it (%s)",
                tx_hash,
                payment.id,
                holder.id,
                holder.status,
            )
        return await self._refuse(payment, metadata, tx_hash, PAYMENT_TRANSACTION_ALREADY_USED)

    async def _refuse(self, payment: Payment, metadata: dict, tx_hash: str, reason: str) -> ConfirmPaymentResponse:
        """
        The transaction cannot pay the payment. A "processing" payment that waited for it fails;
        any other is left as it is (another transaction may still pay it).
        """
        if payment.status == "processing" and not self._waits_for_another(payment, metadata, tx_hash):
            return await self._fail(payment, metadata, tx_hash, reason)
        logger.info("Payment %s: transaction %s refused: %s", payment.id, tx_hash, reason)
        return self._unchanged(payment, reason)

    async def _fail(self, payment: Payment, metadata: dict, tx_hash: str, reason: str) -> ConfirmPaymentResponse:
        """Mark the payment failed, `reason` in error_message; the transaction stays in its metadata."""
        self._record_transaction(payment, metadata, tx_hash)
        payment.status = "failed"
        payment.error_message = reason
        payment.updated_at = datetime.now(UTC)
        self.session.add(payment)
        await self.session.commit()
        logger.warning("Payment %s marked failed: %s", payment.id, reason)

        return ConfirmPaymentResponse(
            success=False,
            message=reason,
            payment_id=str(payment.id),
            payment_status="failed",
            verified_on_chain=False,
        )

    @staticmethod
    def _unchanged(payment: Payment, message: str) -> ConfirmPaymentResponse:
        return ConfirmPaymentResponse(
            success=False,
            message=message,
            payment_id=str(payment.id),
            payment_status=payment.status,
            verified_on_chain=False,
        )

    @staticmethod
    def _record_transaction(payment: Payment, metadata: dict, tx_hash: str) -> None:
        """
        Keep the transaction a payment waits for (or failed with) in its metadata. The txid
        column is left empty: it holds only the transaction that confirmed a payment (before
        2026-12-11 a "processing" payment held its transaction there), so the transaction can
        still confirm the payment it was made for.
        """
        metadata["transaction_hash"] = tx_hash
        payment.metadata_json = json.dumps(metadata)
        payment.txid = None

    # -------------------------------------------------------------------------
    # Checks of a confirmation
    # -------------------------------------------------------------------------

    async def _payment_it_may_pay(
        self, payment_id: UUID, user: User, transaction_hash: str, network: str | None
    ) -> tuple[Payment, dict, str] | ConfirmPaymentResponse:
        """
        The payment, its metadata and the normalized transaction hash, when Etherscan's answer
        decides whether the transaction pays it; otherwise the answer to the confirmation.
        """
        # Find payment (locked until this transaction ends)
        payment = await self._get_user_payment(payment_id, user.id, for_update=True)
        if not payment:
            return ConfirmPaymentResponse(
                success=False,
                message="Payment not found",
            )

        # Check payment status
        if payment.status == "confirmed":
            if self._confirmed_with(payment, transaction_hash, network):
                return await self._already_confirmed(payment)
            return ConfirmPaymentResponse(
                success=False,
                message="Payment already confirmed",
                payment_id=str(payment.id),
                payment_status=payment.status,
            )

        if payment.status not in ["pending", "processing", "failed"]:
            return ConfirmPaymentResponse(
                success=False,
                message=f"Cannot confirm payment with status: {payment.status}",
                payment_id=str(payment.id),
                payment_status=payment.status,
            )

        metadata = self._get_payment_metadata(payment)

        # BUG-337: a BSV transaction cannot be shown to pay the plan's MNEE amount. The payment
        # stays as it is (no "processing", no transaction recorded); so does one on any other
        # network than Ethereum.
        network_refusal = self._network_refusal(network, metadata.get("network"))
        if network_refusal:
            return self._unchanged(payment, network_refusal)

        tx_hash = normalize_transaction_hash(transaction_hash)
        if tx_hash is None:
            return self._unchanged(payment, ETH_TX_HASH_INVALID)

        # One transaction pays one payment (requests from before 2026-12-23 share their amounts).
        holder = await self._transaction_used_elsewhere(tx_hash, payment.id)
        if holder:
            return await self._held_elsewhere(payment, user, metadata, tx_hash, holder)
        return payment, metadata, tx_hash

    @staticmethod
    def _network_refusal(network: str | None, payment_network: object) -> str | None:
        """
        Why a confirmation naming `network` cannot verify a payment requested on
        `payment_network` (None: it can). Both must be Ethereum where they are named.
        """
        named = {name for name in (_network_name(network), _network_name(payment_network)) if name}
        if "bsv" in named:
            return BSV_PAYMENTS_UNAVAILABLE
        if not named <= set(ACCEPTED_NETWORKS):
            return PAYMENT_NETWORK_NOT_ACCEPTED
        return None

    @staticmethod
    def _awaited_transaction(payment: Payment, metadata: dict) -> str | None:
        """The transaction a "processing" payment waits for (in its txid column before 2026-12-11)."""
        return normalize_transaction_hash(metadata.get("transaction_hash")) or normalize_transaction_hash(payment.txid)

    def _waits_for_another(self, payment: Payment, metadata: dict, tx_hash: str) -> bool:
        """Whether the payment is "processing" and waits for another transaction than `tx_hash`."""
        return payment.status == "processing" and self._awaited_transaction(payment, metadata) not in (None, tx_hash)

    def _confirmed_with(self, payment: Payment, transaction_hash: str, network: str | None) -> bool:
        """Whether the confirmed `payment` was confirmed by `transaction_hash` (on an accepted network)."""
        tx_hash = normalize_transaction_hash(transaction_hash)
        return (
            tx_hash is not None
            and tx_hash == normalize_transaction_hash(payment.txid)
            and self._network_refusal(network, self._get_payment_metadata(payment).get("network")) is None
        )

    @staticmethod
    def _awaiting_since(payment: Payment, metadata: dict) -> datetime | None:
        """
        When a "processing" payment began to wait for its transaction; None for one that does not
        wait yet. One left "processing" before 2026-12-14 has no "awaiting_since" in its metadata:
        it began to wait when it was last updated.
        """
        if payment.status != "processing":
            return None
        for value in (metadata.get("awaiting_since"), payment.updated_at, payment.created_at):
            moment = _utc_moment(value)
            if moment is not None:
                return moment
        return None

    async def _transaction_used_elsewhere(self, tx_hash: str, payment_id: UUID):
        """
        The other payment with `tx_hash` in its txid column, whatever its case (a row: id, user_id,
        status), or None: the payment it confirmed. Before 2026-12-11 a "processing" payment had the
        transaction it waited for there: the column is unique, so that one counts too.
        """
        result = await self.session.execute(
            select(Payment.id, Payment.user_id, Payment.status)
            .where(func.lower(Payment.txid) == tx_hash, Payment.id != payment_id)
            .limit(1)
        )
        return result.first()

    async def _verify_blockchain_payment(
        self,
        transaction_hash: str,
        network: str,
        expected_amount: int,
        expected_memo: str,
    ) -> TransactionVerification:
        """Verify payment on blockchain using appropriate service."""
        service = PaymentServiceFactory.get_service(network)

        if not service:
            # A server fault, not the transaction's: it is not checked, and may be later.
            logger.error("No payment service for network: %s", network)
            return TransactionVerification(
                verified=False,
                transaction_hash=transaction_hash,
                network=network,
                error="No payment verification service for this network",
                retryable=True,
            )

        # Get recipient based on network
        if network == "ethereum":
            recipient = self.eth_recipient
        else:
            recipient = self.recipient_address

        return await service.verify_transaction(
            transaction_hash=transaction_hash,
            expected_amount=expected_amount,
            expected_recipient=recipient,
            expected_memo=expected_memo,
        )

    # =========================================================================
    # SUBSCRIPTION ACTIVATION
    # =========================================================================

    async def _activate_subscription(
        self,
        user: User,
        tier: str,
        billing_cycle: str,
        payment: Payment,
    ) -> Subscription:
        """
        Create or update user's subscription. A better plan that began after this payment was
        requested stays (_keeps_running): the payment is confirmed, and changes no plan.
        """
        # Calculate period
        if billing_cycle == "yearly":
            period_end = datetime.now(UTC) + timedelta(days=365)
        else:
            period_end = datetime.now(UTC) + timedelta(days=30)

        # One activation at a time for a merchant: two payments confirmed at the same moment would
        # both create the subscription, and a merchant can have only one.
        await self.session.execute(select(User.id).where(User.id == user.id).with_for_update(key_share=True))

        # Find existing subscription
        result = await self.session.execute(select(Subscription).where(Subscription.user_id == user.id))
        subscription = result.scalar_one_or_none()

        if subscription and self._keeps_running(subscription, payment, tier, period_end):
            logger.warning(
                "Payment %s (%s, %s) confirmed, but user %s keeps the %s plan, which began after its request",
                payment.id,
                tier,
                billing_cycle,
                user.id,
                subscription.tier,
            )
        elif subscription:
            subscription.tier = tier
            subscription.status = "active"
            self._forget_shopify_charge(subscription)
            subscription.current_period_start = datetime.now(UTC)
            subscription.current_period_end = period_end
            subscription.updated_at = datetime.now(UTC)
        else:
            subscription = Subscription(
                user_id=user.id,
                tier=tier,
                status="active",
                current_period_start=datetime.now(UTC),
                current_period_end=period_end,
            )
            self.session.add(subscription)

        # Link payment to subscription
        await self.session.flush()
        payment.subscription_id = subscription.id

        return subscription

    @staticmethod
    def _forget_shopify_charge(subscription: Subscription) -> None:
        """
        The plan is not the one its Shopify charge pays for any more, so the end of that charge must
        not make it Free (BUG-1113). Nothing here ends the charge itself: the log keeps its id.
        """
        if subscription.shopify_charge_id:
            logger.warning(
                "The plan of user %s (now %s) is no longer paid as %s, which Shopify may go on billing",
                subscription.user_id,
                subscription.tier,
                subscription.shopify_charge_id,
            )
        subscription.shopify_charge_id = None
        subscription.shopify_plan_name = None

    @staticmethod
    def _keeps_running(subscription: Subscription, payment: Payment, tier: str, period_end: datetime) -> bool:
        """
        Whether the subscription's plan began after `payment` was requested, still runs, and is
        higher than `tier`, or the same until after `period_end`. A waiting payment can be
        confirmed (by the job, too) after the merchant paid for another plan.
        """
        began, ends = _utc_moment(subscription.current_period_start), _utc_moment(subscription.current_period_end)
        if subscription.status != "active" or subscription.tier not in VALID_TIERS or tier not in VALID_TIERS:
            return False
        if began is None or began <= _utc_moment(payment.created_at) or (ends and ends <= datetime.now(UTC)):
            return False
        running, paid_for = VALID_TIERS.index(subscription.tier), VALID_TIERS.index(tier)
        return running > paid_for or (running == paid_for and (ends is None or ends > period_end))

    # =========================================================================
    # PAYMENT QUERIES
    # =========================================================================

    async def _get_user_payment(
        self,
        payment_id: UUID,
        user_id: UUID,
        for_update: bool = False,
    ) -> Payment | None:
        """
        Get a payment by ID for a specific user. for_update: lock its row until the session's
        transaction ends (SELECT ... FOR UPDATE), and read it afresh.
        """
        statement = select(Payment).where(Payment.id == payment_id).where(Payment.user_id == user_id)
        if for_update:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        result = await self.session.execute(statement)
        return result.scalar_one_or_none()

    def _shown_transaction(self, payment: Payment) -> str | None:
        """The transaction shown for a payment: the one that confirmed it, else the one it waits for or failed with."""
        shown = payment.txid or self._get_payment_metadata(payment).get("transaction_hash")
        return shown if isinstance(shown, str) else None

    def _shown_network(self, payment: Payment) -> str | None:
        """
        The network a payment was requested on ("ethereum", "bsv"), which the payments page links
        its transaction to an explorer of (until 2026-12-14 it was never filled in).
        """
        return _network_name(self._get_payment_metadata(payment).get("network"))

    async def get_payment(
        self,
        payment_id: UUID,
        user: User,
    ) -> PaymentInfo | None:
        """Get payment info for display."""
        payment = await self._get_user_payment(payment_id, user.id)
        if not payment:
            return None

        return PaymentInfo(
            id=str(payment.id),
            amount=payment.amount,
            status=payment.status,
            payment_type=payment.payment_type,
            created_at=payment.created_at,
            transaction_hash=self._shown_transaction(payment),
            network=self._shown_network(payment),
        )

    async def get_payment_history(
        self,
        user: User,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[PaymentInfo], int]:
        """Get user's payment history with total count."""
        # Count total payments for this user
        count_result = await self.session.execute(
            select(func.count()).select_from(Payment).where(Payment.user_id == user.id)
        )
        total = count_result.scalar_one()

        result = await self.session.execute(
            select(Payment)
            .where(Payment.user_id == user.id)
            .order_by(Payment.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        payments = result.scalars().all()

        return [
            PaymentInfo(
                id=str(p.id),
                amount=p.amount,
                status=p.status,
                payment_type=p.payment_type,
                created_at=p.created_at,
                transaction_hash=self._shown_transaction(p),
                network=self._shown_network(p),
            )
            for p in payments
        ], total

    # =========================================================================
    # HELPERS
    # =========================================================================

    def _get_payment_metadata(self, payment: Payment) -> dict:
        """Extract metadata from payment record (always a dict: {} when there is none)."""
        if hasattr(payment, "get_metadata") and callable(payment.get_metadata):
            metadata = payment.get_metadata()
            if metadata and isinstance(metadata, dict):
                return metadata

        if payment.metadata_json:
            try:
                metadata = json.loads(payment.metadata_json)
            except (json.JSONDecodeError, TypeError):
                metadata = None
            if isinstance(metadata, dict):
                return metadata

        return {}
