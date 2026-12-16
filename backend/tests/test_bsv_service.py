"""
Tests for services/payment/bsv_service.py

BSVPaymentService — WhatsOnChain lookups of BSV transactions. It verifies no payment
(BUG-337): WhatsOnChain's transaction data cannot show how much MNEE a BSV transaction
transfers, and the check that summed its satoshi outputs passed a transaction that sent
dust to SSP's address and the rest back to the sender.
"""

import sys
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
_httpx.HTTPStatusError = type(
    "HTTPStatusError",
    (Exception,),
    {
        "__init__": lambda self, *a, **kw: None,
    },
)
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
# every payment service, so whichever test module touches the package first leaves a
# bsv_service built on *its* stand-ins (e.g. a MagicMock base class) in sys.modules.
sys.modules.pop("services.payment.bsv_service", None)
from services.payment.bsv_service import BSVPaymentService

bsv_module = sys.modules["services.payment.bsv_service"]

# Restore
for _m in _MOCKED:
    if _originals[_m] is None:
        sys.modules.pop(_m, None)
    else:
        sys.modules[_m] = _originals[_m]
del _m

SVC_MOD = "services.payment.bsv_service"

# The fixed answer to every BSV payment (BUG-337), as the API returns it.
REFUSAL = (
    "MNEE payments on the BSV network are not accepted: ActualPrice cannot yet check how much "
    "MNEE a BSV transaction transfers. Please pay with MNEE on Ethereum."
)


def _make_service():
    svc = BSVPaymentService()
    svc.api_key = "test-key"
    return svc


# ──────────────────────────────────────────────
# Init / properties
# ──────────────────────────────────────────────
class TestInit:
    def test_network_name(self):
        svc = BSVPaymentService()
        assert svc.network_name == "bsv"

    def test_is_not_available(self):
        """BUG-337: it cannot verify a payment, so PaymentServiceFactory does not offer BSV."""
        svc = BSVPaymentService()
        assert svc.is_available is False

    def test_client_initially_none(self):
        svc = BSVPaymentService()
        assert svc._client is None


# ──────────────────────────────────────────────
# _get_client
# ──────────────────────────────────────────────
class TestGetClient:
    @pytest.mark.asyncio
    async def test_creates_client(self):
        with patch(f"{SVC_MOD}.httpx.AsyncClient") as MockClient:
            MockClient.return_value = MagicMock()
            svc = _make_service()
            await svc._get_client()
            MockClient.assert_called_once()

    @pytest.mark.asyncio
    async def test_caches_client(self):
        """The client is reused for as long as the configured API key is unchanged."""
        with patch(f"{SVC_MOD}.httpx.AsyncClient") as MockClient, patch(f"{SVC_MOD}.settings") as mock_settings:
            mock_settings.WHATSONCHAIN_API_KEY = "my-key"
            MockClient.return_value = MagicMock()
            svc = _make_service()
            first = await svc._get_client()
            second = await svc._get_client()
            assert second is first
            assert MockClient.call_count == 1

    @pytest.mark.asyncio
    async def test_includes_auth_header_when_key(self):
        """The key is read from settings on every call (BUG-181), not from the cached attribute."""
        with patch(f"{SVC_MOD}.httpx.AsyncClient") as MockClient, patch(f"{SVC_MOD}.settings") as mock_settings:
            mock_settings.WHATSONCHAIN_API_KEY = "my-key"
            MockClient.return_value = MagicMock()
            svc = _make_service()
            await svc._get_client()
            call_kw = MockClient.call_args[1]
            assert call_kw["headers"]["Authorization"] == "Bearer my-key"
            assert svc.api_key == "my-key"

    @pytest.mark.asyncio
    async def test_no_auth_header_without_key(self):
        """No API key configured (WhatsOnChain free tier) -> no Authorization header is sent."""
        with patch(f"{SVC_MOD}.httpx.AsyncClient") as MockClient, patch(f"{SVC_MOD}.settings") as mock_settings:
            mock_settings.WHATSONCHAIN_API_KEY = ""
            MockClient.return_value = MagicMock()
            svc = _make_service()
            await svc._get_client()
            assert MockClient.call_args[1]["headers"] == {}

    @pytest.mark.asyncio
    async def test_recreates_client_when_key_rotates(self):
        """BUG-181: a rotated key takes effect without a restart — old client closed, new one built."""
        old_client, new_client = AsyncMock(), AsyncMock()
        with patch(f"{SVC_MOD}.httpx.AsyncClient") as MockClient, patch(f"{SVC_MOD}.settings") as mock_settings:
            MockClient.side_effect = [old_client, new_client]
            mock_settings.WHATSONCHAIN_API_KEY = "old-key"
            svc = _make_service()
            assert await svc._get_client() is old_client
            assert MockClient.call_args[1]["headers"]["Authorization"] == "Bearer old-key"

            mock_settings.WHATSONCHAIN_API_KEY = "new-key"
            assert await svc._get_client() is new_client

            old_client.aclose.assert_awaited_once()
            assert MockClient.call_count == 2
            assert MockClient.call_args[1]["headers"]["Authorization"] == "Bearer new-key"
            assert svc.api_key == "new-key"


# ──────────────────────────────────────────────
# _extract_memo
# ──────────────────────────────────────────────
class TestExtractMemo:
    def test_op_return_hex(self):
        svc = _make_service()
        vout = [
            {
                "scriptPubKey": {
                    "asm": "OP_RETURN " + b"SSP-abc12345".hex(),
                }
            }
        ]
        result = svc._extract_memo(vout)
        assert result is not None
        assert "SSP" in result

    def test_op_false_op_return(self):
        svc = _make_service()
        vout = [
            {
                "scriptPubKey": {
                    "asm": "0 OP_RETURN " + b"hello".hex(),
                }
            }
        ]
        result = svc._extract_memo(vout)
        assert result is not None

    def test_op_return_field(self):
        svc = _make_service()
        vout = [
            {
                "scriptPubKey": {
                    "asm": "some other script",
                    "opReturn": "SSP-12345678",
                }
            }
        ]
        result = svc._extract_memo(vout)
        assert result == "SSP-12345678"

    def test_no_op_return(self):
        svc = _make_service()
        vout = [
            {
                "scriptPubKey": {
                    "asm": "OP_DUP OP_HASH160 abc OP_EQUALVERIFY OP_CHECKSIG",
                }
            }
        ]
        result = svc._extract_memo(vout)
        assert result is None

    def test_empty_vout(self):
        svc = _make_service()
        assert svc._extract_memo([]) is None

    def test_invalid_hex_skipped(self):
        svc = _make_service()
        vout = [
            {
                "scriptPubKey": {
                    "asm": "OP_RETURN ZZZZ",  # not valid hex
                }
            }
        ]
        result = svc._extract_memo(vout)
        assert result is None

    def test_short_decoded_skipped(self):
        svc = _make_service()
        # "ab" decodes to 1 byte — less than 3 chars
        vout = [
            {
                "scriptPubKey": {
                    "asm": "OP_RETURN 6162",  # "ab" — 2 chars, skipped
                }
            }
        ]
        result = svc._extract_memo(vout)
        assert result is None


# ──────────────────────────────────────────────
# verify_transaction (BUG-337: no BSV payment is verified)
# ──────────────────────────────────────────────
SSP_ADDRESS = "1SspMneeWalletForTheTests7Kq"
MEMO = "SSP-abc12345"
STARTER_PRICE = 2_900_000  # 29 MNEE in base units (5 decimals): payment.amount_raw


def _output(value_bsv, address):
    return {"value": value_bsv, "scriptPubKey": {"asm": "OP_DUP OP_HASH160 ab OP_EQUALVERIFY", "addresses": [address]}}


# What the check before 2026-12-11 passed: the memo, one output to SSP's address, and
# outputs worth more than the plan's MNEE base units read as satoshis (5,000,546 sat >=
# 2,900,000). SSP's output is dust (546 sat); the rest goes back to the sender. It says
# nothing of the MNEE it moves: that is in the token's inscription, not in these values.
DUST_PAYMENT = {
    "confirmations": 6,
    "blockheight": 870_000,
    "time": 1_765_400_000,
    "vout": [
        _output(0.00000546, SSP_ADDRESS),
        _output(0.05, "1TheSendersOwnChangeAddress9x"),
        {"value": 0, "scriptPubKey": {"asm": "0 OP_RETURN " + MEMO.encode().hex()}},
    ],
}


def _service_answering(tx_data):
    """A service whose WhatsOnChain client answers every lookup with `tx_data`."""
    svc = _make_service()
    response = MagicMock(status_code=200)
    response.raise_for_status = MagicMock()
    response.json.return_value = tx_data
    client = AsyncMock()
    client.get.return_value = response
    svc._get_client = AsyncMock(return_value=client)
    return svc, client


class TestVerifyTransaction:
    def test_the_refusal_is_one_fixed_message(self):
        assert getattr(bsv_module, "BSV_PAYMENTS_UNAVAILABLE", None) == REFUSAL

    @pytest.mark.asyncio
    async def test_the_dust_payment_is_refused(self):
        """BUG-337: memo, recipient and the satoshi total all passed; the plan's MNEE was never shown to arrive."""
        svc, client = _service_answering(DUST_PAYMENT)

        result = await svc.verify_transaction("txhash", STARTER_PRICE, SSP_ADDRESS, expected_memo=MEMO)

        assert (result.verified, result.transaction_hash, result.error) == (False, "txhash", REFUSAL)
        client.get.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("expected_memo", [MEMO, None], ids=["with-memo", "without-memo"])
    async def test_no_bsv_transaction_is_looked_up_or_verified(self, expected_memo):
        """Whatever the transaction holds: nothing is asked of WhatsOnChain, nothing is verified."""
        svc, client = _service_answering(DUST_PAYMENT)
        svc.get_transaction_status = AsyncMock(side_effect=AssertionError("looked up"))

        result = await svc.verify_transaction("txhash", STARTER_PRICE, SSP_ADDRESS, expected_memo=expected_memo)

        assert (result.verified, result.error) == (False, REFUSAL)
        svc._get_client.assert_not_awaited()
        client.get.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_helpers_that_summed_satoshis_are_gone(self):
        """A repair has to read the token amount from an MNEE indexer, not from the outputs' values."""
        svc = _make_service()
        assert not hasattr(svc, "_get_transaction_amount")
        assert not hasattr(svc, "_verify_recipient")


# ──────────────────────────────────────────────
# get_transaction_status
# ──────────────────────────────────────────────
class TestGetTransactionStatus:
    @pytest.mark.asyncio
    async def test_404_not_found(self):
        svc = _make_service()
        mock_response = MagicMock()
        mock_response.status_code = 404

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_response
        svc._get_client = AsyncMock(return_value=mock_client)
        svc._create_verification_result = MagicMock(return_value=MagicMock(verified=False))

        result = await svc.get_transaction_status("0xbad")
        assert result.verified is False

    @pytest.mark.asyncio
    async def test_confirmed_transaction(self):
        svc = _make_service()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "confirmations": 6,
            "blockheight": 800000,
            "time": 1700000000,
            "vout": [],
        }

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_response
        svc._get_client = AsyncMock(return_value=mock_client)
        svc._create_verification_result = MagicMock(return_value=MagicMock(verified=True))

        result = await svc.get_transaction_status("txhash")
        assert result.verified is True

    @pytest.mark.asyncio
    async def test_unconfirmed_transaction(self):
        svc = _make_service()
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = {
            "confirmations": 0,
            "vout": [],
        }

        mock_client = AsyncMock()
        mock_client.get.return_value = mock_response
        svc._get_client = AsyncMock(return_value=mock_client)
        svc._create_verification_result = MagicMock(return_value=MagicMock(verified=False))

        await svc.get_transaction_status("txhash")
        # verified = confirmations > 0, so False
        verify_call = svc._create_verification_result.call_args[1]
        assert verify_call["verified"] is False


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
        await svc.close()
