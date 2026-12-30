"""
BSV Payment Verification Service

Looks BSV transactions up on WhatsOnChain. It verifies no MNEE payment (BUG-337).

FIX (2026-12-11): MNEE on BSV is a 1Sat Ordinals token. The MNEE a transfer moves is written
in the token's inscription, not in the satoshi value of the transaction's outputs, and
WhatsOnChain's transaction data, all this service reads, cannot say how much MNEE reached
SSP's address. verify_transaction summed the satoshis of every output (the sender's change
included) against the plan's price in MNEE base units and asked only that some output pay
SSP's address: a transaction with the payment's memo, 546 sat to SSP and 0.05 BSV back to
the sender activated the Starter plan. Now every BSV payment is refused with
BSV_PAYMENTS_UNAVAILABLE, and SubscriptionService makes no BSV payment request.

Accepting BSV again needs the MNEE amount of the transfer, to SSP's address, read from an
MNEE indexer (the token's own transfer records), not from the outputs' values.
"""

import logging
from datetime import datetime

import httpx

from core.config import settings
from schemas.payment import TransactionVerification
from services.payment.base import PaymentVerificationService

logger = logging.getLogger(__name__)


# WhatsOnChain API for BSV
WHATSONCHAIN_API_URL = "https://api.whatsonchain.com/v1/bsv/main"

# The answer to every MNEE payment on BSV: a payment request, a confirmation, a webhook report.
BSV_PAYMENTS_UNAVAILABLE = (
    "MNEE payments on the BSV network are not accepted: ActualPrice cannot yet check how much "
    "MNEE a BSV transaction transfers. Please pay with MNEE on Ethereum."
)


class BSVPaymentService(PaymentVerificationService):
    """
    BSV transaction lookups using the WhatsOnChain API.

    MNEE on BSV uses the 1Sat Ordinals/Tokens standard: the amount of a transfer is not in
    the data WhatsOnChain returns for a transaction, so no payment is verified here (see the
    module docstring).
    """

    def __init__(self):
        self.api_key = settings.WHATSONCHAIN_API_KEY
        self._client: httpx.AsyncClient | None = None

    @property
    def network_name(self) -> str:
        return "bsv"

    @property
    def is_available(self) -> bool:
        """Not available for payments: it cannot verify one (BUG-337)."""
        return False

    async def _get_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client. Recreates if API key has changed."""
        current_key = settings.WHATSONCHAIN_API_KEY
        if self._client is None or current_key != self.api_key:
            if self._client is not None:
                await self._client.aclose()
            self.api_key = current_key
            headers = {}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            self._client = httpx.AsyncClient(timeout=30.0, headers=headers)
        return self._client

    async def verify_transaction(
        self,
        transaction_hash: str,
        expected_amount: int,
        expected_recipient: str,
        expected_memo: str | None = None,
    ) -> TransactionVerification:
        """
        Refuse: no BSV transaction can be shown here to pay `expected_amount` of MNEE to
        `expected_recipient` (BUG-337, see the module docstring). Nothing is looked up.
        """
        logger.warning("Refused to verify a BSV payment: BSV-network MNEE payments are not accepted (BUG-337)")
        return self._create_verification_result(
            verified=False,
            transaction_hash=transaction_hash,
            error=BSV_PAYMENTS_UNAVAILABLE,
        )

    async def get_transaction_status(
        self,
        transaction_hash: str,
    ) -> TransactionVerification:
        """
        Get BSV transaction details from WhatsOnChain.
        """
        try:
            client = await self._get_client()

            # Get transaction details
            url = f"{WHATSONCHAIN_API_URL}/tx/hash/{transaction_hash}"
            response = await client.get(url)

            if response.status_code == 404:
                return self._create_verification_result(
                    verified=False,
                    transaction_hash=transaction_hash,
                    error="Transaction not found",
                )

            response.raise_for_status()
            tx_data = response.json()

            # Extract memo from OP_RETURN outputs
            memo = self._extract_memo(tx_data.get("vout", []))

            # Get confirmations
            confirmations = tx_data.get("confirmations", 0)
            block_height = tx_data.get("blockheight")

            # Get timestamp
            timestamp = None
            if tx_data.get("time"):
                timestamp = datetime.fromtimestamp(tx_data["time"])

            # Transaction found and has confirmations = verified
            verified = confirmations > 0

            return self._create_verification_result(
                verified=verified,
                transaction_hash=transaction_hash,
                memo=memo,
                confirmations=confirmations,
                block_height=block_height,
                timestamp=timestamp,
                error=None if verified else "Transaction unconfirmed",
            )

        except httpx.HTTPStatusError as e:
            logger.error(f"HTTP error getting BSV transaction {transaction_hash}: {e.response.status_code}")
            return self._create_verification_result(
                verified=False,
                transaction_hash=transaction_hash,
                error=f"API error: {e.response.status_code}",
            )
        except Exception as e:
            logger.error(f"Error getting BSV transaction {transaction_hash}: {type(e).__name__}")
            return self._create_verification_result(
                verified=False,
                transaction_hash=transaction_hash,
                error=str(e),
            )

    def _extract_memo(self, vout: list) -> str | None:
        """
        Extract memo from OP_RETURN output.

        HandCash and RelayX include memos in OP_RETURN outputs.
        """
        for output in vout:
            script_pub_key = output.get("scriptPubKey", {})
            asm = script_pub_key.get("asm", "")

            # Check for OP_RETURN
            if asm.startswith("OP_RETURN") or asm.startswith("0 OP_RETURN"):
                # Try to decode hex data after OP_RETURN
                parts = asm.split()
                for part in parts:
                    if part not in ["OP_RETURN", "OP_FALSE", "0"]:
                        try:
                            # Try to decode as hex string
                            decoded = bytes.fromhex(part).decode("utf-8", errors="ignore")
                            if decoded and len(decoded) > 2:
                                return decoded
                        except (ValueError, UnicodeDecodeError):
                            continue

            # Also check opReturn field if present
            op_return = script_pub_key.get("opReturn")
            if op_return:
                return op_return

        return None

    async def close(self):
        """Close the HTTP client."""
        if self._client:
            await self._client.aclose()
            self._client = None


# Singleton instance
bsv_payment_service = BSVPaymentService()
