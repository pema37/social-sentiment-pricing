"""
Ethereum Payment Verification Service

Verifies MNEE ERC-20 token payments on Ethereum mainnet using Etherscan API.

FIX (2026-12-11, auth-rv-1): a payment is verified only by a transaction that succeeded and whose
Transfer events of the MNEE contract send SSP's address the payment's amount. Before:
  * the amount was checked only when it was not 0 (`if tx_info.amount_raw:`), so a 0-MNEE
    transfer to SSP's address (an ERC-20 accepts one) confirmed any plan;
  * it was compared in plan-price units (10**-5 MNEE) with the token's (10**-18 MNEE), within 1%
    either way: the 29 MNEE the payments page sends was refused as an "Amount mismatch", and
    2,900,000 token units (0.0000000000029 MNEE) passed;
  * only the first MNEE Transfer event of the transaction was read, whoever it paid;
  * MNEE_CONTRACT_ADDRESS had one character wrong (...Ef82EB93... for ...EfB2EB93...; the latter
    is the address frontend/lib/web3/config.ts pays and the only one with a valid EIP-55
    checksum), so no Transfer of the real token was recognised;
  * Etherscan's V1 endpoint, which it asked, is retired; exception text went into `error`.
`error` now holds one of the fixed texts below, and `retryable` tells a transaction that cannot
be checked yet (not shown by Etherscan yet, Etherscan unreachable) from one that cannot pay.

FIX (2026-12-23, BUG-554): the transfer must send exactly the payment's amount (before: at least
that), which is what ties it to one payment request, and its block needs REQUIRED_CONFIRMATIONS.
A block whose time cannot be read is not checked yet: SubscriptionService compares that time with
the request's.
"""

import logging
import re
from datetime import UTC, datetime
from decimal import Decimal

import httpx

from core.config import settings
from schemas.payment import TransactionVerification
from services.payment.base import PaymentVerificationService

logger = logging.getLogger(__name__)


# The MNEE stablecoin's ERC-20 contract on Ethereum mainnet, EIP-55 checksummed: the address the
# payments page pays (frontend/lib/web3/config.ts, MNEE_CONTRACT_ADDRESSES[mainnet.id]).
MNEE_CONTRACT_ADDRESS = "0x8ccedbAe4916b79da7F3F612EfB2EB93A2bFD6cF"

# The token counts MNEE in 10**-18 (its decimals: MNEE_TOKEN.decimals in frontend/lib/web3/config.ts,
# which the payments page transfers with). Plan prices count it in 10**-5 (Payment.amount_raw,
# verify_transaction's expected_amount: 29 MNEE = 2,900,000), MNEE's unit on BSV.
MNEE_TOKEN_DECIMALS = 18
MNEE_PRICE_DECIMALS = 5
TOKEN_UNITS_PER_PRICE_UNIT = 10 ** (MNEE_TOKEN_DECIMALS - MNEE_PRICE_DECIMALS)

# Etherscan API V2: one endpoint for every chain, named by `chainid` (V1, api.etherscan.io/api, is retired)
ETHERSCAN_API_URL = "https://api.etherscan.io/v2/api"
ETHEREUM_MAINNET_CHAIN_ID = "1"

# How many blocks must follow a transaction's block before it confirms a payment (about three
# minutes): until then a reorganisation of the chain may still drop the transaction.
REQUIRED_CONFIRMATIONS = 12

# keccak256("Transfer(address,address,uint256)"): topic 0 of an ERC-20 Transfer event
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

# What verify_transaction answers in `error` (merchants are shown these texts as they are; for
# ETH_TX_WRONG_AMOUNT, one that names the amount).
# The transaction cannot pay the payment; checking it again changes nothing:
ETH_TX_HASH_INVALID = "This is not an Ethereum transaction hash: 0x followed by 64 hexadecimal characters."
ETH_TX_FAILED = "The transaction failed on Ethereum, so it transferred no MNEE."
ETH_TX_NOT_MNEE = "The transaction is not a transfer of the MNEE token."
ETH_TX_WRONG_RECIPIENT = "The transaction does not send MNEE to ActualPrice's payment address."
ETH_TX_WRONG_AMOUNT = "The transaction does not send exactly the MNEE amount of this payment."
ETH_PRICE_MISSING = "This payment has no price to check a transaction against."
ETH_REFUSALS = frozenset(
    {
        ETH_TX_HASH_INVALID,
        ETH_TX_FAILED,
        ETH_TX_NOT_MNEE,
        ETH_TX_WRONG_RECIPIENT,
        ETH_TX_WRONG_AMOUNT,
        ETH_PRICE_MISSING,
    }
)
# Not checked yet (retryable=True): checking the same transaction again later may verify it.
ETH_TX_NOT_FOUND_YET = "The transaction is not on Ethereum yet, or Etherscan does not show it yet."
ETH_TX_UNCHECKED = "Etherscan could not be asked about the transaction."
ETH_TX_NOT_FINAL_YET = (
    "The transaction is on Ethereum, but not final yet. Ethereum needs about three minutes for that. Try again then."
)
ETH_NOT_CONFIGURED = "Ethereum payments are not configured: no Etherscan API key or payment address."

_TX_HASH = re.compile(r"0x[0-9a-f]{64}")
_ADDRESS = re.compile(r"0x[0-9a-f]{40}")

# How much of what Etherscan answers in place of a receipt is logged
_LOGGED_REASON_LENGTH = 200


def normalize_transaction_hash(value: object) -> str | None:
    """`value` as an Ethereum transaction hash (lower case, 0x and 64 hex digits), or None if it is not one."""
    if not isinstance(value, str):
        return None
    candidate = value.strip().lower()
    return candidate if _TX_HASH.fullmatch(candidate) else None


def _normalize_address(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip().lower()
    return candidate if _ADDRESS.fullmatch(candidate) else None


def _hex_int(value: object) -> int | None:
    try:
        return int(value, 16) if isinstance(value, str) else None
    except ValueError:
        return None


def _mnee_text(token_units: int) -> str:
    """Token units as MNEE with 2 decimals (29 * 10**18 -> "29.00")."""
    return f"{Decimal(token_units) / (10**MNEE_TOKEN_DECIMALS):.2f}"


class EthereumPaymentService(PaymentVerificationService):
    """
    Ethereum payment verification using Etherscan API.

    Verifies ERC-20 MNEE token transfers on Ethereum mainnet.
    """

    def __init__(self):
        self.api_key = settings.ETHERSCAN_API_KEY
        self.mnee_contract = MNEE_CONTRACT_ADDRESS.lower()
        self._client: httpx.AsyncClient | None = None

    @property
    def network_name(self) -> str:
        return "ethereum"

    @property
    def is_available(self) -> bool:
        """Service is available only when API key is configured."""
        return bool(self.api_key)

    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client."""
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0)
        return self._client

    def _unverified(self, transaction_hash: str, error: str, retryable: bool = False, **fields):
        return self._create_verification_result(
            verified=False, transaction_hash=transaction_hash, error=error, retryable=retryable, **fields
        )

    async def verify_transaction(
        self,
        transaction_hash: str,
        expected_amount: int,
        expected_recipient: str,
        expected_memo: str | None = None,
    ) -> TransactionVerification:
        """
        Verify that a transaction paid exactly `expected_amount` of MNEE to `expected_recipient`.

        Args:
            transaction_hash: Ethereum transaction hash (0x and 64 hex digits, any case)
            expected_amount: the payment's amount in 10**-5 MNEE (Payment.amount_raw: 29 MNEE = 2900000)
            expected_recipient: SSP's Ethereum address
            expected_memo: Not used for Ethereum (no memo field)

        Verified only when the transaction succeeded, its Transfer events of the MNEE contract to
        `expected_recipient` add up to exactly `expected_amount` (amount_raw: what they add up to,
        in token units; from_address: the first one's sender), the time of its block could be read
        (timestamp) and REQUIRED_CONFIRMATIONS blocks follow that block. Otherwise `error` is one
        of this module's fixed texts, and `retryable` says whether checking the same transaction
        again later may verify it; with ETH_TX_NOT_FINAL_YET, timestamp is set too.
        """
        tx_hash = normalize_transaction_hash(transaction_hash)
        if tx_hash is None:
            return self._unverified(str(transaction_hash), ETH_TX_HASH_INVALID)

        recipient = _normalize_address(expected_recipient)
        if recipient is None or not self.api_key:
            logger.error(
                "Ethereum payment %s not checked: ETHERSCAN_API_KEY or SSP_ETH_WALLET_ADDRESS is not set", tx_hash
            )
            return self._unverified(tx_hash, ETH_NOT_CONFIGURED, retryable=True)

        if isinstance(expected_amount, bool) or not isinstance(expected_amount, int) or expected_amount <= 0:
            logger.error("Ethereum payment %s not checked: the payment has no price (%r)", tx_hash, expected_amount)
            return self._unverified(tx_hash, ETH_PRICE_MISSING)
        required = expected_amount * TOKEN_UNITS_PER_PRICE_UNIT

        receipt, refusal = await self._successful_receipt(tx_hash)
        if refusal is not None:
            return refusal

        transfers = self._mnee_transfers(receipt.get("logs"))
        if not transfers:
            return self._unverified(tx_hash, ETH_TX_NOT_MNEE)

        to_ssp = [transfer for transfer in transfers if transfer["to"] == recipient]
        if not to_ssp:
            return self._unverified(tx_hash, ETH_TX_WRONG_RECIPIENT)

        paid = sum(transfer["amount_raw"] for transfer in to_ssp)
        details = {"from_address": to_ssp[0]["from"], "to_address": recipient, "amount_raw": paid}
        if paid != required:
            logger.warning(
                "Ethereum payment %s refused: %s MNEE token units sent to SSP, %s required", tx_hash, paid, required
            )
            return self._unverified(tx_hash, ETH_TX_WRONG_AMOUNT, **details)

        block_number = _hex_int(receipt.get("blockNumber"))
        block_time = await self._get_block_timestamp(block_number) if block_number is not None else None
        if block_time is None:
            return self._unverified(tx_hash, ETH_TX_UNCHECKED, retryable=True)

        # 0 when the number cannot be read: not final yet, as far as we know.
        confirmations = await self._get_confirmations(block_number)
        details |= {"confirmations": confirmations, "block_height": block_number, "timestamp": block_time}
        if confirmations < REQUIRED_CONFIRMATIONS:
            return self._unverified(tx_hash, ETH_TX_NOT_FINAL_YET, retryable=True, **details)

        return self._create_verification_result(
            verified=True, transaction_hash=tx_hash, amount=_mnee_text(paid), **details
        )

    async def get_transaction_status(
        self,
        transaction_hash: str,
    ) -> TransactionVerification:
        """
        What a transaction did with MNEE, without checking it against a payment.

        Verified when it succeeded and holds a Transfer event of the MNEE contract; from/to and
        amount_raw (token units) are the first such event's. Refusals and `retryable` as in
        verify_transaction.
        """
        tx_hash = normalize_transaction_hash(transaction_hash)
        if tx_hash is None:
            return self._unverified(str(transaction_hash), ETH_TX_HASH_INVALID)
        if not self.api_key:
            logger.error("Ethereum transaction %s not looked up: ETHERSCAN_API_KEY is not set", tx_hash)
            return self._unverified(tx_hash, ETH_NOT_CONFIGURED, retryable=True)

        receipt, refusal = await self._successful_receipt(tx_hash)
        if refusal is not None:
            return refusal

        transfer = self._parse_transfer_logs(receipt.get("logs"))
        if transfer is None:
            return self._unverified(tx_hash, ETH_TX_NOT_MNEE)

        block_number = _hex_int(receipt.get("blockNumber"))
        return self._create_verification_result(
            verified=True,
            transaction_hash=tx_hash,
            from_address=transfer["from"],
            to_address=transfer["to"],
            amount_raw=transfer["amount_raw"],
            amount=_mnee_text(transfer["amount_raw"]),
            confirmations=await self._get_confirmations(block_number) if block_number is not None else 0,
            block_height=block_number,
            timestamp=await self._get_block_timestamp(block_number) if block_number is not None else None,
        )

    def _query(self, **params) -> dict:
        """Parameters of an Etherscan V2 call on Ethereum mainnet."""
        query = {"chainid": ETHEREUM_MAINNET_CHAIN_ID, **params}
        if self.api_key:
            query["apikey"] = self.api_key
        return query

    async def _successful_receipt(self, tx_hash: str) -> tuple[dict | None, TransactionVerification | None]:
        """
        (receipt, None) for a transaction that succeeded; otherwise (None, the unverified result).

        Etherscan's proxy module answers {"result": <receipt>}, {"result": null} while the
        transaction is not mined or not indexed, a NOTOK text in "result" (rate limit, API key)
        or a JSON-RPC "error". Only the receipt is read; nothing Etherscan says reaches `error`.
        """
        unchecked = self._unverified(tx_hash, ETH_TX_UNCHECKED, retryable=True)
        try:
            client = await self._get_client()
            response = await client.get(
                ETHERSCAN_API_URL,
                params=self._query(module="proxy", action="eth_getTransactionReceipt", txhash=tx_hash),
            )
            if response.status_code != 200:
                logger.warning("Etherscan answered HTTP %s for the receipt of %s", response.status_code, tx_hash)
                return None, unchecked
            answer = response.json()
        except Exception as exc:  # network error, timeout, a body that is not JSON
            logger.warning("Etherscan could not be asked for the receipt of %s (%s)", tx_hash, type(exc).__name__)
            return None, unchecked

        if not isinstance(answer, dict) or "error" in answer or "result" not in answer:
            self._log_no_receipt(tx_hash, answer.get("error", answer) if isinstance(answer, dict) else answer)
            return None, unchecked
        receipt = answer.get("result")
        if receipt is None:
            return None, self._unverified(tx_hash, ETH_TX_NOT_FOUND_YET, retryable=True)
        if not isinstance(receipt, dict):
            # A NOTOK answer: "result" says why (a rate limit, a refused API key, ...)
            self._log_no_receipt(tx_hash, receipt)
            return None, unchecked

        # A successful transaction has status 0x1; a reverted one transferred nothing.
        if receipt.get("status") != "0x1":
            return None, self._unverified(tx_hash, ETH_TX_FAILED)
        return receipt, None

    def _log_no_receipt(self, tx_hash: str, reason: object) -> None:
        """
        Log what Etherscan answered in place of a receipt: cut short, without the API key, and at
        ERROR when it is about the key (until that is fixed no payment can be checked; before
        2026-12-14 only "NOTOK" was logged, so a refused key looked like a rate limit).
        """
        text = str(reason)
        if self.api_key:
            text = text.replace(self.api_key, "[API key]")
        text = text[:_LOGGED_REASON_LENGTH]
        about_the_key = "api key" in text.lower() or "apikey" in text.lower()
        logger.log(
            logging.ERROR if about_the_key else logging.WARNING,
            "Etherscan answered %r instead of the receipt of %s",
            text,
            tx_hash,
        )

    def _mnee_transfers(self, logs: object) -> list[dict]:
        """
        The Transfer events of the MNEE contract in a receipt's logs, as {from, to, amount_raw}
        (lower-case addresses, amount in token units). Anything else is left out: other
        contracts and events, logs removed by a reorganisation, malformed entries.
        """
        transfers = []
        for log in logs if isinstance(logs, list) else []:
            if not isinstance(log, dict) or log.get("removed") is True:
                continue
            if str(log.get("address", "")).lower() != self.mnee_contract:
                continue
            topics = log.get("topics")
            # Transfer(address indexed from, address indexed to, uint256 value): exactly 3 topics
            if not isinstance(topics, list) or len(topics) != 3 or str(topics[0]).lower() != TRANSFER_TOPIC:
                continue
            amount = _hex_int(log.get("data"))
            if amount is None:
                continue
            transfers.append(
                {
                    "from": "0x" + str(topics[1])[-40:].lower(),
                    "to": "0x" + str(topics[2])[-40:].lower(),
                    "amount_raw": amount,
                }
            )
        return transfers

    def _parse_transfer_logs(self, logs: list) -> dict | None:
        """
        The first MNEE Transfer event of a receipt's logs ({from, to, amount_raw}), or None.

        Transfer event signature: Transfer(address,address,uint256)
        Topic0: 0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef
        """
        transfers = self._mnee_transfers(logs)
        return transfers[0] if transfers else None

    async def _get_confirmations(self, block_number: int) -> int:
        """Get number of confirmations for a block."""
        try:
            client = await self._get_client()
            response = await client.get(ETHERSCAN_API_URL, params=self._query(module="proxy", action="eth_blockNumber"))
            data = response.json()

            current_block = int(data.get("result", "0x0"), 16)
            return max(0, current_block - block_number)

        except Exception:
            return 0

    async def _get_block_timestamp(self, block_number: int) -> datetime | None:
        """Get timestamp for a block."""
        try:
            client = await self._get_client()
            response = await client.get(
                ETHERSCAN_API_URL,
                params=self._query(
                    module="proxy", action="eth_getBlockByNumber", tag=hex(block_number), boolean="false"
                ),
            )
            data = response.json()

            if data.get("result"):
                timestamp = int(data["result"].get("timestamp", "0x0"), 16)
                if timestamp:
                    return datetime.fromtimestamp(timestamp, tz=UTC)

            return None

        except Exception:
            return None

    async def close(self):
        """Close the HTTP client."""
        if self._client:
            await self._client.aclose()
            self._client = None


# Singleton instance
ethereum_payment_service = EthereumPaymentService()
