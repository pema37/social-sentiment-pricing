"""
Tests for services/payment/subscription_service.py

SubscriptionService — plans, subscription queries, payment creation,
blockchain verification, subscription activation.
"""

import json
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, call, patch
from uuid import uuid4

import pytest

# ── Import isolation ──────────────────────────────────────────────
_MOCKED = [
    "sqlalchemy",
    "sqlalchemy.ext",
    "sqlalchemy.ext.asyncio",
    "sqlmodel",
    "models.user",
    "models.product",
    "models.subscription",
    "models.payment",
    "services.payment.base",
    "schemas.payment",
]

_originals = {m: sys.modules.get(m) for m in _MOCKED}
for _m in _MOCKED:
    sys.modules[_m] = MagicMock()

# Force fresh import of service under test
sys.modules.pop("services.payment.subscription_service", None)


# PlanInfo — simple stand-in
class _FakePlanInfo:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


class _FakeSubscriptionInfo:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


class _FakePaymentRequest:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


class _FakePaymentInfo:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


class _FakeConfirmResponse:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


class _FakeVerification:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


_schema_mod = sys.modules["schemas.payment"]
_schema_mod.PlanInfo = _FakePlanInfo
_schema_mod.SubscriptionInfo = _FakeSubscriptionInfo
_schema_mod.PaymentRequest = _FakePaymentRequest
_schema_mod.PaymentInfo = _FakePaymentInfo
_schema_mod.ConfirmPaymentResponse = _FakeConfirmResponse
_schema_mod.TransactionVerification = _FakeVerification

# models.subscription
_sub_mod = sys.modules["models.subscription"]
_sub_mod.Subscription = MagicMock
_sub_mod.TIER_LIMITS_STR = {
    "free": {"products": 5},
    "starter": {"products": 50},
    "professional": {"products": 500},
    "enterprise": {"products": -1},
}

# models.payment
_pay_mod = sys.modules["models.payment"]
_pay_mod.Payment = MagicMock

# services.payment.base
_base_mod = sys.modules["services.payment.base"]
_base_mod.PaymentServiceFactory = MagicMock()

from services.payment.subscription_service import (
    PLANS,
    VALID_TIERS,
    SubscriptionService,
)

# Restore
for _m in _MOCKED:
    if _originals[_m] is None:
        sys.modules.pop(_m, None)
    else:
        sys.modules[_m] = _originals[_m]
del _m

SVC_MOD = "services.payment.subscription_service"

# The fixed answer to a BSV-network payment (BUG-337: a BSV transaction cannot be shown to
# pay the plan's MNEE amount, so no BSV payment request is made and none is verified).
BSV_REFUSAL = (
    "MNEE payments on the BSV network are not accepted: ActualPrice cannot yet check how much "
    "MNEE a BSV transaction transfers. Please pay with MNEE on Ethereum."
)


# ── Helpers ───────────────────────────────────────────────────────


def _make_service():
    session = AsyncMock()
    session.add = MagicMock()  # AsyncSession.add() is synchronous
    svc = SubscriptionService(session=session)
    return svc


def _make_user(user_id=None):
    user = MagicMock()
    user.id = user_id or uuid4()
    user.email = "test@example.com"
    return user


class _Column:
    """Stand-in for a mapped column: comparing it yields a readable (column, operator, value) filter."""

    def __init__(self, name):
        self.name = name

    def __eq__(self, other):
        return (self.name, "==", other)

    def __ge__(self, other):
        return (self.name, ">=", other)

    def __hash__(self):
        return hash(self.name)


def _payment_model():
    """Stand-in for the Payment model so the pending-payment query can be built and inspected."""
    return MagicMock(
        user_id=_Column("user_id"),
        status=_Column("status"),
        payment_type=_Column("payment_type"),
        created_at=_Column("created_at"),
    )


def _pending_payment(tier="starter", billing_cycle="monthly", network="bsv"):
    """A pending Payment row as the idempotency lookup sees it."""
    payment = MagicMock()
    payment.id = uuid4()
    payment.get_metadata.return_value = {"tier": tier, "billing_cycle": billing_cycle, "network": network}
    return payment


def _service_for_a_new_request():
    """No recent request for the plan is found; the new one asks for the price plus 37 price units (BUG-554)."""
    svc = _make_service()
    svc.eth_recipient = "0xaddr"
    svc._find_pending_payment = AsyncMock(return_value=None)
    svc._amount_of_its_own = AsyncMock(side_effect=lambda price_raw, user_id: price_raw + 37)
    return svc


def _service_with_pending(*payments):
    """Service whose session returns `payments` for the pending-payment query."""
    svc = _make_service()
    result = MagicMock()
    result.scalars.return_value.all.return_value = list(payments)
    svc.session.execute.return_value = result
    return svc


# ──────────────────────────────────────────────
# PLANS / VALID_TIERS
# ──────────────────────────────────────────────
class TestPlanConstants:
    def test_four_plans(self):
        assert len(PLANS) == 4

    def test_plan_tiers(self):
        tiers = [p.tier for p in PLANS]
        assert tiers == ["free", "starter", "professional", "enterprise"]

    def test_free_plan_zero_price(self):
        free = PLANS[0]
        assert free.price_monthly == 0
        assert free.price_yearly == 0

    def test_enterprise_unlimited(self):
        ent = PLANS[3]
        assert ent.product_limit == -1

    def test_valid_tiers(self):
        assert VALID_TIERS == ["free", "starter", "professional", "enterprise"]

    def test_each_plan_has_features(self):
        for plan in PLANS:
            assert isinstance(plan.features, list)
            assert len(plan.features) > 0


# ──────────────────────────────────────────────
# __init__
# ──────────────────────────────────────────────
class TestInit:
    def test_stores_session(self):
        svc = _make_service()
        assert svc.session is not None

    def test_recipient_address(self):
        svc = _make_service()
        assert svc.recipient_address is not None


# ──────────────────────────────────────────────
# get_all_plans / get_plan / get_product_limit
# ──────────────────────────────────────────────
class TestPlanQueries:
    def test_get_all_plans(self):
        svc = _make_service()
        plans = svc.get_all_plans()
        assert len(plans) == 4

    def test_get_plan_exists(self):
        svc = _make_service()
        plan = svc.get_plan("starter")
        assert plan is not None
        assert plan.tier == "starter"

    def test_get_plan_not_found(self):
        svc = _make_service()
        assert svc.get_plan("nonexistent") is None

    def test_get_product_limit_free(self):
        svc = _make_service()
        assert svc.get_product_limit("free") == 5

    def test_get_product_limit_starter(self):
        svc = _make_service()
        assert svc.get_product_limit("starter") == 50

    def test_get_product_limit_professional(self):
        svc = _make_service()
        assert svc.get_product_limit("professional") == 500

    def test_get_product_limit_enterprise(self):
        svc = _make_service()
        assert svc.get_product_limit("enterprise") == -1

    def test_get_product_limit_unknown_defaults_free(self):
        svc = _make_service()
        assert svc.get_product_limit("unknown") == 5


# ──────────────────────────────────────────────
# _get_recipient_for_network
# ──────────────────────────────────────────────
class TestGetRecipientForNetwork:
    def test_bsv_returns_bsv_address(self):
        svc = _make_service()
        svc.recipient_address = "$pema12@handcash.io"
        result = svc._get_recipient_for_network("bsv")
        assert result == "$pema12@handcash.io"

    def test_ethereum_returns_eth_address(self):
        svc = _make_service()
        svc.eth_recipient = "0xdeadbeef"
        result = svc._get_recipient_for_network("ethereum")
        assert result == "0xdeadbeef"

    def test_ethereum_no_address_raises(self):
        svc = _make_service()
        svc.eth_recipient = ""
        with pytest.raises(ValueError, match="Ethereum"):
            svc._get_recipient_for_network("ethereum")


# ──────────────────────────────────────────────
# create_subscription_payment
# ──────────────────────────────────────────────
class TestCreateSubscriptionPayment:
    @pytest.mark.asyncio
    async def test_invalid_tier_raises(self):
        svc = _make_service()
        with pytest.raises(ValueError, match="Invalid tier"):
            await svc.create_subscription_payment(_make_user(), "invalid_tier")

    @pytest.mark.asyncio
    async def test_free_tier_raises(self):
        svc = _make_service()
        with pytest.raises(ValueError, match="Free tier"):
            await svc.create_subscription_payment(_make_user(), "free")

    @pytest.mark.asyncio
    async def test_invalid_network_raises(self):
        svc = _make_service()
        with pytest.raises(ValueError, match="Invalid network"):
            await svc.create_subscription_payment(_make_user(), "starter", network="bitcoin")

    @pytest.mark.asyncio
    async def test_returns_tuple(self):
        svc = _service_for_a_new_request()

        with patch(f"{SVC_MOD}.Payment") as MockPayment:
            mock_payment = MagicMock(id=uuid4(), amount_raw=2_900_037)
            MockPayment.return_value = mock_payment

            with patch(f"{SVC_MOD}.PaymentRequest") as MockReq:
                MockReq.return_value = MagicMock()
                result = await svc.create_subscription_payment(_make_user(), "starter", network="ethereum")

        assert isinstance(result, tuple)
        assert len(result) == 2
        request, payment = result
        assert request is MockReq.return_value
        assert payment is mock_payment
        svc.session.add.assert_called_once_with(mock_payment)
        svc.session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_yearly_uses_yearly_price(self):
        svc = _service_for_a_new_request()
        user = _make_user()

        with patch(f"{SVC_MOD}.Payment") as MockPayment:
            MockPayment.return_value = MagicMock(id=uuid4(), amount_raw=29_000_037)
            await svc.create_subscription_payment(user, "starter", billing_cycle="yearly", network="ethereum")

        # starter yearly = 290 MNEE, and a reference of its own (2026-12-23)
        svc._amount_of_its_own.assert_awaited_once_with(29_000_000, user.id)
        pay_call = MockPayment.call_args[1]
        assert (pay_call["amount"], pay_call["amount_raw"]) == ("290.00037", 29_000_037)
        # The idempotency lookup is keyed on the same user / tier / billing cycle / network
        svc._find_pending_payment.assert_awaited_once_with(user.id, "starter", "yearly", "ethereum")

    @pytest.mark.asyncio
    async def test_monthly_uses_monthly_price(self):
        svc = _service_for_a_new_request()

        with patch(f"{SVC_MOD}.Payment") as MockPayment:
            MockPayment.return_value = MagicMock(id=uuid4(), amount_raw=2_900_037)
            await svc.create_subscription_payment(_make_user(), "starter", billing_cycle="monthly", network="ethereum")

        # starter monthly = 29 MNEE, and a reference of its own (2026-12-23)
        pay_call = MockPayment.call_args[1]
        assert (pay_call["amount"], pay_call["amount_raw"]) == ("29.00037", 2_900_037)

    @pytest.mark.asyncio
    async def test_reuses_recent_pending_payment(self):
        """BUG-079: a retry or double-click gets the existing pending payment back, not a duplicate."""
        svc = _make_service()
        svc.eth_recipient = "0xaddr"
        existing = _pending_payment(tier="starter", billing_cycle="yearly", network="ethereum")
        existing.amount_raw = 29_000_512
        svc._find_pending_payment = AsyncMock(return_value=existing)
        user = _make_user()

        with patch(f"{SVC_MOD}.Payment") as MockPayment:
            request, payment = await svc.create_subscription_payment(
                user, "starter", billing_cycle="yearly", network="ethereum"
            )

        svc._find_pending_payment.assert_awaited_once_with(user.id, "starter", "yearly", "ethereum")
        assert payment is existing
        # Nothing new is written
        MockPayment.assert_not_called()
        svc.session.add.assert_not_called()
        svc.session.commit.assert_not_awaited()
        # The payment request points at the existing record
        assert request.payment_id == str(existing.id)
        assert request.memo == f"SSP-{str(existing.id)[:8]}"
        # Its own amount, not the plan's price (2026-12-23): the merchant may have paid it already
        assert request.amount == "290.00512"
        assert request.amount_raw == 29_000_512
        assert request.recipient_address == "0xaddr"
        assert request.network == "ethereum"
        assert request.network_options == ["ethereum"]

    @pytest.mark.asyncio
    async def test_a_new_request_offers_only_ethereum(self):
        svc = _service_for_a_new_request()

        with patch(f"{SVC_MOD}.Payment") as MockPayment:
            MockPayment.return_value = MagicMock(id=uuid4(), amount_raw=2_900_037)
            request, _ = await svc.create_subscription_payment(_make_user(), "starter", network="ethereum")

        assert (request.network, request.recipient_address, request.amount_raw) == ("ethereum", "0xaddr", 2_900_037)
        assert request.network_options == ["ethereum"]

    @pytest.mark.asyncio
    async def test_the_default_network_is_ethereum(self):
        """auth-rv-6 (2026-12-11): the default was "bsv", which is always refused (BUG-337)."""
        svc = _service_for_a_new_request()

        with patch(f"{SVC_MOD}.Payment") as MockPayment:
            MockPayment.return_value = MagicMock(id=uuid4(), amount_raw=2_900_037)
            request, _ = await svc.create_subscription_payment(_make_user(), "starter")

        assert (request.network, request.recipient_address, request.network_options) == (
            "ethereum",
            "0xaddr",
            ["ethereum"],
        )

    @pytest.mark.asyncio
    async def test_a_bsv_payment_request_is_refused(self):
        """BUG-337: nothing could verify the payment; no request is made, none is stored."""
        svc = _make_service()
        svc.recipient_address = "1SspMneeWalletForTheTests7Kq"
        svc._find_pending_payment = AsyncMock(return_value=None)

        with patch(f"{SVC_MOD}.Payment") as MockPayment, pytest.raises(ValueError) as refused:
            await svc.create_subscription_payment(_make_user(), "starter", network="bsv")

        assert str(refused.value) == BSV_REFUSAL
        MockPayment.assert_not_called()
        svc._find_pending_payment.assert_not_awaited()
        svc.session.add.assert_not_called()
        svc.session.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_pending_bsv_payment_is_not_handed_out_again(self):
        """A BSV request made before the refusal is not returned by the idempotency lookup either."""
        svc = _make_service()
        svc.recipient_address = "1SspMneeWalletForTheTests7Kq"
        svc._find_pending_payment = AsyncMock(return_value=_pending_payment(network="bsv"))

        with pytest.raises(ValueError, match="BSV network are not accepted"):
            await svc.create_subscription_payment(_make_user(), "starter", network="bsv")

        svc._find_pending_payment.assert_not_awaited()


# ──────────────────────────────────────────────
# _find_pending_payment (BUG-079 idempotency lookup)
# ──────────────────────────────────────────────
class TestFindPendingPayment:
    @staticmethod
    async def _find(svc, tier="starter", billing_cycle="monthly", network="bsv"):
        with patch(f"{SVC_MOD}.Payment", _payment_model()):
            return await svc._find_pending_payment(uuid4(), tier, billing_cycle, network)

    @pytest.mark.asyncio
    async def test_returns_payment_with_same_params(self):
        match = _pending_payment("starter", "monthly", "bsv")
        svc = _service_with_pending(match)
        assert await self._find(svc) is match

    @pytest.mark.asyncio
    async def test_skips_payments_for_other_params(self):
        other_tier = _pending_payment(tier="professional")
        match = _pending_payment()
        svc = _service_with_pending(other_tier, match)
        assert await self._find(svc) is match

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "pending",
        [{"tier": "professional"}, {"billing_cycle": "yearly"}, {"network": "ethereum"}],
        ids=["different-tier", "different-billing-cycle", "different-network"],
    )
    async def test_different_params_do_not_match(self, pending):
        svc = _service_with_pending(_pending_payment(**pending))
        assert await self._find(svc) is None

    @pytest.mark.asyncio
    async def test_no_pending_payments(self):
        svc = _service_with_pending()
        assert await self._find(svc) is None

    @pytest.mark.asyncio
    async def test_payment_without_metadata_is_ignored(self):
        payment = MagicMock()
        payment.get_metadata.return_value = None
        svc = _service_with_pending(payment)
        assert await self._find(svc) is None

    @pytest.mark.asyncio
    async def test_query_limited_to_users_pending_subscription_payments_from_last_hour(self):
        svc = _service_with_pending()
        user_id = uuid4()
        model = _payment_model()

        earliest = datetime.now(UTC) - timedelta(hours=1)
        with patch(f"{SVC_MOD}.Payment", model), patch(f"{SVC_MOD}.select") as mock_select:
            await svc._find_pending_payment(user_id, "starter", "monthly", "bsv")
        latest = datetime.now(UTC) - timedelta(hours=1)

        mock_select.assert_called_once_with(model)
        where = mock_select.return_value.where
        filters = {(column, op): value for column, op, value in where.call_args.args}
        assert len(filters) == 4
        assert filters[("user_id", "==")] == user_id
        assert filters[("status", "==")] == "pending"
        assert filters[("payment_type", "==")] == "subscription"
        assert earliest <= filters[("created_at", ">=")] <= latest
        svc.session.execute.assert_awaited_once_with(where.return_value)


# ──────────────────────────────────────────────
# confirm_payment
# ──────────────────────────────────────────────
class TestConfirmPayment:
    @pytest.mark.asyncio
    async def test_payment_not_found(self):
        svc = _make_service()
        svc._get_user_payment = AsyncMock(return_value=None)

        result = await svc.confirm_payment(uuid4(), _make_user(), "0xhash")
        assert result.success is False
        assert "not found" in result.message.lower()

    @pytest.mark.asyncio
    async def test_already_confirmed(self):
        svc = _make_service()
        payment = MagicMock(status="confirmed", id=uuid4())
        svc._get_user_payment = AsyncMock(return_value=payment)

        result = await svc.confirm_payment(uuid4(), _make_user(), "0xhash")
        assert result.success is False
        assert "already confirmed" in result.message.lower()

    @pytest.mark.asyncio
    async def test_invalid_status(self):
        svc = _make_service()
        payment = MagicMock(status="cancelled", id=uuid4())
        svc._get_user_payment = AsyncMock(return_value=payment)

        result = await svc.confirm_payment(uuid4(), _make_user(), "0xhash")
        assert result.success is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("network", ["bsv", "BSV", " bsv "])
    async def test_a_bsv_payment_is_never_verified(self, network):
        """BUG-337: refused before any lookup; the payment is left as it was, nothing is activated."""
        svc = _make_service()
        payment = MagicMock(status="pending", id=uuid4(), txid=None, amount_raw=2_900_000)
        svc._get_user_payment = AsyncMock(return_value=payment)
        svc._verify_blockchain_payment = AsyncMock(side_effect=AssertionError("verified on chain"))
        svc._activate_subscription = AsyncMock(side_effect=AssertionError("activated"))

        result = await svc.confirm_payment(payment.id, _make_user(), "a-bsv-txid", network=network)

        assert (result.success, result.message, result.verified_on_chain) == (False, BSV_REFUSAL, False)
        assert (result.payment_id, result.payment_status) == (str(payment.id), "pending")
        assert (payment.status, payment.txid) == ("pending", None)
        svc._verify_blockchain_payment.assert_not_awaited()
        svc.session.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_without_a_network_a_bsv_payment_is_still_refused(self):
        """
        auth-rv-6 (2026-12-11): the network defaulted to "bsv"; now a confirmation that names none
        is checked on the network the payment was requested on, and a BSV one is still refused.
        """
        svc = _make_service()
        payment = MagicMock(status="pending", id=uuid4(), txid=None)
        payment.get_metadata.return_value = {"tier": "starter", "billing_cycle": "monthly", "network": "bsv"}
        svc._get_user_payment = AsyncMock(return_value=payment)
        svc._verify_blockchain_payment = AsyncMock(side_effect=AssertionError("verified on chain"))

        result = await svc.confirm_payment(payment.id, _make_user(), "a-bsv-txid")

        assert (result.success, result.message, result.payment_status) == (False, BSV_REFUSAL, "pending")
        svc._verify_blockchain_payment.assert_not_awaited()
        svc.session.commit.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("network", [{"network": "ethereum"}, {}], ids=["ethereum", "not-named"])
    async def test_an_ethereum_payment_is_still_verified_and_activates_the_plan(self, network):
        """
        Verified on chain, then the plan of the payment is activated. Since 2026-12-11 (auth-rv-3)
        the payment row is locked when it is checked, the hash must be a transaction hash
        (lower-cased) and one no other payment holds ("0xhash" was accepted as one). Both are
        checked again once Etherscan has answered (BUG-727).
        """
        tx_hash = "0x" + "ab" * 32
        svc = _make_service()
        now = datetime.now(UTC)
        payment = MagicMock(status="pending", id=uuid4(), txid=None, amount_raw=2_900_000, created_at=now)
        payment.get_metadata.return_value = {"tier": "starter", "billing_cycle": "monthly", "network": "ethereum"}
        svc._get_user_payment = AsyncMock(return_value=payment)
        svc._transaction_used_elsewhere = AsyncMock(return_value=False)
        verified = _FakeVerification(verified=True, from_address="0xpayer", error=None, timestamp=now)
        svc._verify_blockchain_payment = AsyncMock(return_value=verified)
        svc._activate_subscription = AsyncMock(return_value=MagicMock(tier="starter", status="active"))
        user = _make_user()

        result = await svc.confirm_payment(payment.id, user, " 0x" + "AB" * 32 + " ", **network)

        assert svc._get_user_payment.await_args_list == [call(payment.id, user.id, for_update=True)] * 2
        assert svc._transaction_used_elsewhere.await_args_list == [call(tx_hash, payment.id)] * 2
        svc._verify_blockchain_payment.assert_awaited_once_with(
            transaction_hash=tx_hash,
            network="ethereum",
            expected_amount=2_900_000,
            expected_memo=f"SSP-{str(payment.id)[:8]}",
        )
        svc._activate_subscription.assert_awaited_once_with(
            user=user, tier="starter", billing_cycle="monthly", payment=payment
        )
        assert (result.success, result.subscription_tier, result.verified_on_chain) == (True, "starter", True)
        assert (payment.status, payment.txid, payment.from_address) == ("confirmed", tx_hash, "0xpayer")
        assert svc.session.commit.await_count == 2  # before Etherscan is asked, and the outcome

    @pytest.mark.asyncio
    async def test_a_transaction_whose_time_is_not_known_confirms_nothing(self):
        """The time ties a transfer to its request (BUG-554); a verifier that leaves it out is not believed."""
        svc = _make_service()
        payment = MagicMock(status="pending", id=uuid4(), txid=None, amount_raw=2_900_000, created_at=datetime.now(UTC))
        payment.get_metadata.return_value = {"tier": "starter", "billing_cycle": "monthly", "network": "ethereum"}
        svc._get_user_payment = AsyncMock(return_value=payment)
        svc._transaction_used_elsewhere = AsyncMock(return_value=None)
        verified = _FakeVerification(verified=True, from_address="0xpayer", error=None, timestamp=None)
        svc._verify_blockchain_payment = AsyncMock(return_value=verified)
        svc._activate_subscription = AsyncMock(side_effect=AssertionError("activated"))

        result = await svc.confirm_payment(payment.id, _make_user(), "0x" + "ab" * 32)

        assert (result.success, result.payment_status, payment.txid) == (False, "pending", None)

    @pytest.mark.asyncio
    async def test_a_malformed_hash_is_refused_before_any_lookup(self):
        """auth-rv-1 (2026-12-11): "0xhash" was looked up on Etherscan, and stored as the payment's txid."""
        svc = _make_service()
        payment = MagicMock(status="pending", id=uuid4(), txid=None, amount_raw=2_900_000)
        payment.get_metadata.return_value = {"tier": "starter", "billing_cycle": "monthly", "network": "ethereum"}
        svc._get_user_payment = AsyncMock(return_value=payment)
        svc._verify_blockchain_payment = AsyncMock(side_effect=AssertionError("verified on chain"))

        result = await svc.confirm_payment(payment.id, _make_user(), "0xhash", network="ethereum")

        assert (result.success, result.payment_status) == (False, "pending")
        assert result.message == "This is not an Ethereum transaction hash: 0x followed by 64 hexadecimal characters."
        assert (payment.status, payment.txid) == ("pending", None)
        svc.session.commit.assert_not_awaited()


# ──────────────────────────────────────────────
# _get_payment_metadata
# ──────────────────────────────────────────────
class TestGetPaymentMetadata:
    def test_from_get_metadata(self):
        svc = _make_service()
        payment = MagicMock()
        payment.get_metadata.return_value = {"tier": "starter"}
        result = svc._get_payment_metadata(payment)
        assert result["tier"] == "starter"

    def test_from_metadata_json(self):
        svc = _make_service()
        payment = MagicMock(spec=["metadata_json"])
        payment.metadata_json = json.dumps({"tier": "professional"})
        result = svc._get_payment_metadata(payment)
        assert result["tier"] == "professional"

    def test_invalid_json_returns_empty(self):
        svc = _make_service()
        payment = MagicMock(spec=["metadata_json"])
        payment.metadata_json = "not-json"
        result = svc._get_payment_metadata(payment)
        assert result == {}

    def test_no_metadata_returns_empty(self):
        svc = _make_service()
        payment = MagicMock(spec=["metadata_json"])
        payment.metadata_json = None
        result = svc._get_payment_metadata(payment)
        assert result == {}

    def test_get_metadata_returns_none_falls_to_json(self):
        svc = _make_service()
        payment = MagicMock()
        payment.get_metadata.return_value = None
        payment.metadata_json = json.dumps({"billing_cycle": "yearly"})
        result = svc._get_payment_metadata(payment)
        assert result["billing_cycle"] == "yearly"
