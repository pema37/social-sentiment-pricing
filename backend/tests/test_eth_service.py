"""
Tests for services/payment/eth_service.py

EthereumPaymentService — Etherscan-based MNEE ERC-20 verification.
"""

import sys
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ── Import isolation ──────────────────────────────────────────────
_MOCKED = [
    "httpx",
    "services.payment.base",
    "schemas.payment",
]
_originals = {m: sys.modules.get(m) for m in _MOCKED}

# httpx
_httpx = MagicMock()
_httpx.AsyncClient = MagicMock
sys.modules["httpx"] = _httpx


# base
class _FakePaymentBase:
    def _create_verification_result(self, **kwargs):
        return MagicMock(**kwargs)


_base_mod = MagicMock()
_base_mod.PaymentVerificationService = _FakePaymentBase
sys.modules["services.payment.base"] = _base_mod


# schemas.payment
class _FakeVerification:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


_schema_mod = MagicMock()
_schema_mod.TransactionVerification = _FakeVerification
sys.modules["schemas.payment"] = _schema_mod

# Force fresh import of the service under test. services/payment/__init__.py imports
# every payment service, so whichever test module touches the package first leaves an
# eth_service built on *its* stand-ins (e.g. a MagicMock base class) in sys.modules.
sys.modules.pop("services.payment.eth_service", None)
from services.payment.eth_service import (
    ETH_TX_NOT_FINAL_YET,
    ETH_TX_UNCHECKED,
    ETH_TX_WRONG_AMOUNT,
    ETH_TX_WRONG_RECIPIENT,
    MNEE_CONTRACT_ADDRESS,
    TOKEN_UNITS_PER_PRICE_UNIT,
    EthereumPaymentService,
)

# Restore
for _m in _MOCKED:
    if _originals[_m] is None:
        sys.modules.pop(_m, None)
    else:
        sys.modules[_m] = _originals[_m]
del _m

SVC_MOD = "services.payment.eth_service"


# ── Helpers ───────────────────────────────────────────────────────


def _make_service():
    svc = EthereumPaymentService()
    svc.api_key = "test-key"
    return svc


# ──────────────────────────────────────────────
# Init / properties
# ──────────────────────────────────────────────
class TestInit:
    def test_network_name(self):
        svc = EthereumPaymentService()
        assert svc.network_name == "ethereum"

    def test_is_available_true(self):
        """Available once an Etherscan API key is configured (BUG-179)."""
        with patch(f"{SVC_MOD}.settings") as mock_settings:
            mock_settings.ETHERSCAN_API_KEY = "etherscan-key"
            svc = EthereumPaymentService()
        assert svc.api_key == "etherscan-key"
        assert svc.is_available is True

    def test_is_available_false_without_api_key(self):
        """No Etherscan API key -> Ethereum must not be reported as available (BUG-179)."""
        with patch(f"{SVC_MOD}.settings") as mock_settings:
            mock_settings.ETHERSCAN_API_KEY = ""
            svc = EthereumPaymentService()
        assert svc.is_available is False

    def test_client_initially_none(self):
        svc = EthereumPaymentService()
        assert svc._client is None

    def test_mnee_contract_lowercase(self):
        svc = EthereumPaymentService()
        assert svc.mnee_contract == MNEE_CONTRACT_ADDRESS.lower()


# ──────────────────────────────────────────────
# _get_client
# ──────────────────────────────────────────────
class TestGetClient:
    @pytest.mark.asyncio
    async def test_creates_client(self):
        with patch(f"{SVC_MOD}.httpx.AsyncClient") as MockClient:
            mock_instance = MagicMock()
            MockClient.return_value = mock_instance
            svc = _make_service()
            client = await svc._get_client()
            assert client is mock_instance

    @pytest.mark.asyncio
    async def test_caches_client(self):
        with patch(f"{SVC_MOD}.httpx.AsyncClient") as MockClient:
            MockClient.return_value = MagicMock()
            svc = _make_service()
            await svc._get_client()
            await svc._get_client()
            assert MockClient.call_count == 1


# ──────────────────────────────────────────────
# _parse_transfer_logs
# ──────────────────────────────────────────────
class TestParseTransferLogs:
    TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

    def test_valid_mnee_transfer(self):
        svc = _make_service()
        from_addr = "0x" + "a" * 40
        to_addr = "0x" + "b" * 40
        logs = [
            {
                "address": MNEE_CONTRACT_ADDRESS.lower(),
                "topics": [
                    self.TRANSFER_TOPIC,
                    "0x" + "0" * 24 + "a" * 40,
                    "0x" + "0" * 24 + "b" * 40,
                ],
                "data": hex(2900000),
            }
        ]
        result = svc._parse_transfer_logs(logs)
        assert result is not None
        assert result["from"] == from_addr
        assert result["to"] == to_addr
        assert result["amount_raw"] == 2900000

    def test_wrong_contract(self):
        svc = _make_service()
        logs = [
            {
                "address": "0x0000000000000000000000000000000000000000",
                "topics": [self.TRANSFER_TOPIC, "0x" + "0" * 64, "0x" + "0" * 64],
                "data": "0x100",
            }
        ]
        assert svc._parse_transfer_logs(logs) is None

    def test_wrong_topic(self):
        svc = _make_service()
        logs = [
            {
                "address": MNEE_CONTRACT_ADDRESS.lower(),
                "topics": ["0xdeadbeef", "0x" + "0" * 64, "0x" + "0" * 64],
                "data": "0x100",
            }
        ]
        assert svc._parse_transfer_logs(logs) is None

    def test_too_few_topics(self):
        svc = _make_service()
        logs = [
            {
                "address": MNEE_CONTRACT_ADDRESS.lower(),
                "topics": [self.TRANSFER_TOPIC],
                "data": "0x100",
            }
        ]
        assert svc._parse_transfer_logs(logs) is None

    def test_empty_logs(self):
        svc = _make_service()
        assert svc._parse_transfer_logs([]) is None

    def test_multiple_logs_finds_mnee(self):
        svc = _make_service()
        logs = [
            {  # Not MNEE
                "address": "0x0000000000000000000000000000000000000000",
                "topics": [self.TRANSFER_TOPIC, "0x" + "0" * 64, "0x" + "0" * 64],
                "data": "0x100",
            },
            {  # MNEE
                "address": MNEE_CONTRACT_ADDRESS.lower(),
                "topics": [
                    self.TRANSFER_TOPIC,
                    "0x" + "0" * 24 + "c" * 40,
                    "0x" + "0" * 24 + "d" * 40,
                ],
                "data": hex(5000000),
            },
        ]
        result = svc._parse_transfer_logs(logs)
        assert result is not None
        assert result["amount_raw"] == 5000000


# ──────────────────────────────────────────────
# verify_transaction
# ──────────────────────────────────────────────
TX_HASH = "0x" + "ab" * 32
SSP = "0x" + "5b" * 20
PRICE = 2_900_000  # 29 MNEE as Payment.amount_raw stores it (10**-5 MNEE)
MADE = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)  # when the transaction's block was made


def _receipt(*transfers):
    """A successful receipt whose logs are MNEE Transfer events (recipient, amount in token units)."""
    return {
        "status": "0x1",
        "blockNumber": hex(100),
        "logs": [
            {
                "address": MNEE_CONTRACT_ADDRESS.lower(),
                "topics": [TestParseTransferLogs.TRANSFER_TOPIC, "0x" + "0" * 24 + "a" * 40, "0x" + "0" * 24 + to[2:]],
                "data": hex(amount),
            }
            for to, amount in transfers
        ],
    }


def _service_reading(receipt, confirmations=12):
    svc = _make_service()
    svc._successful_receipt = AsyncMock(return_value=(receipt, None))
    svc._get_confirmations = AsyncMock(return_value=confirmations)
    svc._get_block_timestamp = AsyncMock(return_value=MADE)
    return svc


class TestVerifyTransaction:
    """
    Until 2026-12-11 (auth-rv-1) verify_transaction took get_transaction_status's first MNEE
    transfer and compared its amount, when it was not 0, within 1% of the price, in another unit;
    these tests pinned that (with "0xabc" as the hash). Now: the receipt's MNEE transfers to the
    recipient must add up to the price in the token's units (10**13 per price unit): exactly, and
    with 12 confirmations, since 2026-12-23 (BUG-554).
    """

    @pytest.mark.asyncio
    async def test_a_receipt_that_cannot_pay_passes_through(self):
        svc = _make_service()
        refused = MagicMock(verified=False)
        svc._successful_receipt = AsyncMock(return_value=(None, refused))

        result = await svc.verify_transaction(TX_HASH, PRICE, SSP)
        assert result is refused

    @pytest.mark.asyncio
    async def test_recipient_mismatch(self):
        svc = _service_reading(_receipt(("0x" + "c" * 40, PRICE * TOKEN_UNITS_PER_PRICE_UNIT)))

        result = await svc.verify_transaction(TX_HASH, PRICE, SSP)
        assert (result.verified, result.error) == (False, ETH_TX_WRONG_RECIPIENT)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "amount",
        [0, PRICE, PRICE * TOKEN_UNITS_PER_PRICE_UNIT - 1, PRICE * TOKEN_UNITS_PER_PRICE_UNIT + 1],
        ids=["zero", "the-price-in-price-units", "one-token-unit-short", "one-token-unit-more"],
    )
    async def test_amount_mismatch(self, amount):
        svc = _service_reading(_receipt((SSP, amount)))

        result = await svc.verify_transaction(TX_HASH, PRICE, SSP)
        assert (result.verified, result.error) == (False, ETH_TX_WRONG_AMOUNT)

    @pytest.mark.asyncio
    async def test_the_price_in_token_units_is_verified(self):
        svc = _service_reading(_receipt((SSP, PRICE * TOKEN_UNITS_PER_PRICE_UNIT)))

        result = await svc.verify_transaction(TX_HASH, PRICE, SSP)
        assert (result.verified, result.amount, result.amount_raw) == (True, "29.00", 29 * 10**18)
        assert (result.to_address, result.confirmations, result.block_height, result.timestamp) == (SSP, 12, 100, MADE)

    @pytest.mark.asyncio
    async def test_eleven_confirmations_are_too_few(self):
        svc = _service_reading(_receipt((SSP, PRICE * TOKEN_UNITS_PER_PRICE_UNIT)), confirmations=11)

        result = await svc.verify_transaction(TX_HASH, PRICE, SSP)
        assert (result.verified, result.error, result.retryable) == (False, ETH_TX_NOT_FINAL_YET, True)
        assert (result.confirmations, result.timestamp) == (11, MADE)

    @pytest.mark.asyncio
    async def test_exception_returns_unverified(self):
        svc = _make_service()
        svc._get_client = AsyncMock(side_effect=Exception("network"))

        result = await svc.verify_transaction(TX_HASH, PRICE, SSP)
        assert (result.verified, result.error, result.retryable) == (False, ETH_TX_UNCHECKED, True)


# ──────────────────────────────────────────────
# close
# ──────────────────────────────────────────────
class TestClose:
    @pytest.mark.asyncio
    async def test_closes_client(self):
        svc = _make_service()
        mock_client = AsyncMock()
        svc._client = mock_client
        await svc.close()
        mock_client.aclose.assert_called_once()
        assert svc._client is None

    @pytest.mark.asyncio
    async def test_no_client_noop(self):
        svc = _make_service()
        svc._client = None
        await svc.close()  # No error
