"""
An MNEE payment on Ethereum is verified only by a transaction that succeeded and whose Transfer
events of the MNEE contract pay SSP's address the payment's amount (auth-rv-1): exactly that amount
and with 12 confirmations since 2026-12-23 (BUG-554), at least the plan's price before.

Until 2026-12-11 EthereumPaymentService.verify_transaction
  * checked the amount only when it was not 0 (`if tx_info.amount_raw:`), so a 0-MNEE transfer to
    SSP's address (an ERC-20 accepts one) confirmed any plan;
  * compared the amount in plan-price units (10**-5 MNEE, Payment.amount_raw) with the token's
    units (10**-18 MNEE, the unit the payments page transfers in), within 1% either way, and read
    only the first MNEE Transfer event of the transaction, whoever it paid;
  * looked for Transfer events of a contract address with one character wrong
    (...Ef82EB93..., the real MNEE contract is ...EfB2EB93...: only the latter has a valid
    EIP-55 checksum, and it is the one frontend/lib/web3/config.ts pays);
  * asked Etherscan's retired V1 endpoint, and put exception text in `error`.

The real service runs here; Etherscan is replaced (conftest.network): every request it is sent
is recorded, and one nothing was prepared for fails the test.
"""

import importlib
import logging
from datetime import UTC, datetime

import httpx
import pytest
import pytest_asyncio

ETHERSCAN_V2 = "https://api.etherscan.io/v2/api"
KEY = "test-etherscan-key"

# The MNEE ERC-20 on Ethereum mainnet: frontend/lib/web3/config.ts, MNEE_CONTRACT_ADDRESSES[mainnet.id]
MNEE = "0x8ccedbAe4916b79da7F3F612EfB2EB93A2bFD6cF"
MISSPELT_MNEE = "0x8ccedbAe4916b79da7F3F612Ef82EB93A2bFD6cF"  # what the backend looked for until 2026-12-11
USDT = "0xdAC17F958D2ee523a2206206994597C13D831ec7"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

SSP = "0x" + "5b" * 20  # SSP_ETH_WALLET_ADDRESS
PAYER = "0x" + "a" * 40
SOMEONE_ELSE = "0x" + "c" * 40
TX = "0x" + "e7" * 32
BLOCK = 21_000_000
BLOCK_TIME = 1_765_400_000

MNEE_IN_TOKEN_UNITS = 10**18  # the ERC-20's decimals: 18
STARTER_PRICE = 2_900_000  # 29 MNEE as Payment.amount_raw stores it (10**-5 MNEE)
STARTER_IN_TOKEN_UNITS = 29 * MNEE_IN_TOKEN_UNITS

# The fixed texts verify_transaction answers in `error`.
HASH_INVALID = "This is not an Ethereum transaction hash: 0x followed by 64 hexadecimal characters."
FAILED = "The transaction failed on Ethereum, so it transferred no MNEE."
NOT_MNEE = "The transaction is not a transfer of the MNEE token."
WRONG_RECIPIENT = "The transaction does not send MNEE to ActualPrice's payment address."
WRONG_AMOUNT = "The transaction does not send exactly the MNEE amount of this payment."
NO_PRICE = "This payment has no price to check a transaction against."
NOT_FOUND_YET = "The transaction is not on Ethereum yet, or Etherscan does not show it yet."
UNCHECKED = "Etherscan could not be asked about the transaction."
NOT_FINAL_YET = (
    "The transaction is on Ethereum, but not final yet. Ethereum needs about three minutes for that. Try again then."
)
NOT_CONFIGURED = "Ethereum payments are not configured: no Etherscan API key or payment address."


# ---------------------------------------------------------------------------
# Etherscan's answers
# ---------------------------------------------------------------------------


def etherscan(**params) -> str:
    """The URL of an Etherscan V2 call on Ethereum mainnet, with the API key."""
    return str(httpx.URL(ETHERSCAN_V2, params={"chainid": "1", **params, "apikey": KEY}))


def word(value: int) -> str:
    return "0x" + format(value, "064x")


def topic(address: str) -> str:
    return "0x" + "0" * 24 + address[2:].lower()


def transfer(amount: int, to: str = SSP, sender: str = PAYER, contract: str = MNEE) -> dict:
    """A Transfer event as Etherscan shows it in a receipt."""
    return {
        "address": contract.lower(),
        "topics": [TRANSFER_TOPIC, topic(sender), topic(to)],
        "data": word(amount),
        "blockNumber": hex(BLOCK),
        "transactionHash": TX,
        "logIndex": "0x0",
        "removed": False,
    }


def receipt(*logs, status: str = "0x1") -> dict:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "transactionHash": TX,
            "status": status,
            "blockNumber": hex(BLOCK),
            "from": PAYER,
            "to": MNEE.lower(),
            "logs": list(logs),
        },
    }


def answer_receipt(network, response, tx: str = TX) -> None:
    if isinstance(response, dict):
        response = httpx.Response(200, json=response)
    network.answer("GET", etherscan(module="proxy", action="eth_getTransactionReceipt", txhash=tx), response)


def answer_block(network) -> None:
    """What a transfer of the right amount also asks: the block's time and the chain's height (confirmations)."""
    network.answer(
        "GET",
        etherscan(module="proxy", action="eth_blockNumber"),
        httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": hex(BLOCK + 12)}),
    )
    network.answer(
        "GET",
        etherscan(module="proxy", action="eth_getBlockByNumber", tag=hex(BLOCK), boolean="false"),
        httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"timestamp": hex(BLOCK_TIME)}}),
    )


def outcome(result) -> tuple:
    return result.verified, result.error, result.retryable


def service_logs(caplog) -> list:
    """What the payment services logged (httpx's own records left out)."""
    return [record for record in caplog.records if record.name.startswith("services.payment")]


@pytest_asyncio.fixture
async def eth():
    """A fresh EthereumPaymentService with an Etherscan key (its HTTP client is built in the test)."""
    service = importlib.import_module("services.payment.eth_service").EthereumPaymentService()
    service.api_key = KEY
    yield service
    await service.close()


async def verify(eth, tx: str = TX, price: int = STARTER_PRICE, recipient: str = SSP):
    return await eth.verify_transaction(tx, price, recipient)


# ---------------------------------------------------------------------------
# The amount
# ---------------------------------------------------------------------------


class TestTheAmount:
    async def test_a_zero_value_transfer_is_refused(self, eth, network):
        answer_receipt(network, receipt(transfer(0)))

        assert outcome(await verify(eth)) == (False, WRONG_AMOUNT, False)

    async def test_one_unit_less_than_the_price_is_refused(self, eth, network):
        answer_receipt(network, receipt(transfer(STARTER_IN_TOKEN_UNITS - 1)))

        assert outcome(await verify(eth)) == (False, WRONG_AMOUNT, False)

    async def test_the_price_in_price_units_is_dust_and_is_refused(self, eth, network):
        """2,900,000 token units is 0.0000000000029 MNEE: the price must be read in the token's units."""
        answer_receipt(network, receipt(transfer(STARTER_PRICE)))

        assert outcome(await verify(eth)) == (False, WRONG_AMOUNT, False)

    async def test_the_exact_price_is_verified(self, eth, network):
        answer_receipt(network, receipt(transfer(STARTER_IN_TOKEN_UNITS)))
        answer_block(network)

        result = await verify(eth)

        assert outcome(result) == (True, None, False)
        assert (result.amount_raw, result.amount, result.from_address, result.to_address) == (
            STARTER_IN_TOKEN_UNITS,
            "29.00",
            PAYER,
            SSP,
        )
        assert (result.transaction_hash, result.network, result.block_height, result.confirmations) == (
            TX,
            "ethereum",
            BLOCK,
            12,
        )
        assert result.timestamp == datetime.fromtimestamp(BLOCK_TIME, tz=UTC)

    @pytest.mark.parametrize("more", [1, MNEE_IN_TOKEN_UNITS], ids=["a-token-unit", "an-mnee"])
    async def test_more_than_the_price_is_refused(self, eth, network, more):
        """Verified until 2026-12-23: any transfer of the price or more paid any payment (BUG-554)."""
        answer_receipt(network, receipt(transfer(STARTER_IN_TOKEN_UNITS + more)))

        assert outcome(await verify(eth)) == (False, WRONG_AMOUNT, False)

    async def test_the_transfers_to_ssp_in_one_transaction_are_added_up(self, eth, network):
        half = STARTER_IN_TOKEN_UNITS // 2
        answer_receipt(network, receipt(transfer(half), transfer(STARTER_IN_TOKEN_UNITS - half)))
        answer_block(network)

        result = await verify(eth)

        assert outcome(result) == (True, None, False)
        assert result.amount_raw == STARTER_IN_TOKEN_UNITS

    async def test_mnee_sent_to_others_in_the_same_transaction_does_not_count(self, eth, network):
        answer_receipt(
            network,
            receipt(transfer(20 * MNEE_IN_TOKEN_UNITS, to=SOMEONE_ELSE), transfer(9 * MNEE_IN_TOKEN_UNITS)),
        )

        assert outcome(await verify(eth)) == (False, WRONG_AMOUNT, False)

    @pytest.mark.parametrize("price", [0, -1], ids=["zero", "negative"])
    async def test_a_payment_without_a_price_never_verifies(self, eth, network, price):
        """A 0-MNEE transfer sends a price of 0: such a payment is refused before any lookup."""
        assert outcome(await verify(eth, price=price)) == (False, NO_PRICE, False)
        assert network.sent == []


# ---------------------------------------------------------------------------
# The token
# ---------------------------------------------------------------------------


class TestTheToken:
    async def test_a_transfer_of_another_token_is_refused(self, eth, network):
        answer_receipt(network, receipt(transfer(STARTER_IN_TOKEN_UNITS, contract=USDT)))

        assert outcome(await verify(eth)) == (False, NOT_MNEE, False)

    async def test_the_misspelt_contract_address_is_not_mnee(self, eth, network):
        answer_receipt(network, receipt(transfer(STARTER_IN_TOKEN_UNITS, contract=MISSPELT_MNEE)))

        assert outcome(await verify(eth)) == (False, NOT_MNEE, False)

    async def test_a_transaction_without_transfer_events_is_refused(self, eth, network):
        answer_receipt(network, receipt())

        assert outcome(await verify(eth)) == (False, NOT_MNEE, False)

    def test_the_contract_is_the_one_the_payments_page_pays(self):
        eth_service = importlib.import_module("services.payment.eth_service")

        assert eth_service.MNEE_CONTRACT_ADDRESS == MNEE
        assert eth_service.MNEE_TOKEN_DECIMALS == 18

    def test_its_eip55_checksum_is_valid_and_the_old_one_was_not(self):
        address = importlib.import_module("services.payment.eth_service").MNEE_CONTRACT_ADDRESS

        assert eip55(address) == address
        assert eip55(MISSPELT_MNEE) != MISSPELT_MNEE


# ---------------------------------------------------------------------------
# The recipient
# ---------------------------------------------------------------------------


class TestTheRecipient:
    async def test_mnee_sent_to_another_address_is_refused(self, eth, network):
        answer_receipt(network, receipt(transfer(STARTER_IN_TOKEN_UNITS, to=SOMEONE_ELSE)))

        assert outcome(await verify(eth)) == (False, WRONG_RECIPIENT, False)

    async def test_ssps_address_is_matched_whatever_its_case(self, eth, network):
        answer_receipt(network, receipt(transfer(STARTER_IN_TOKEN_UNITS)))
        answer_block(network)

        result = await verify(eth, recipient="0x" + SSP[2:].upper())

        assert outcome(result) == (True, None, False)
        assert result.to_address == SSP

    @pytest.mark.parametrize("recipient", ["", "not-an-address"], ids=["unset", "malformed"])
    async def test_no_payment_address_configured(self, eth, network, recipient):
        assert outcome(await verify(eth, recipient=recipient)) == (False, NOT_CONFIGURED, True)
        assert network.sent == []


# ---------------------------------------------------------------------------
# The transaction
# ---------------------------------------------------------------------------


class TestTheTransaction:
    async def test_a_failed_transaction_is_refused(self, eth, network):
        answer_receipt(network, receipt(transfer(STARTER_IN_TOKEN_UNITS), status="0x0"))

        assert outcome(await verify(eth)) == (False, FAILED, False)

    @pytest.mark.parametrize("tx", ["0xabc", TX + "00", "e7" * 32, f"{TX}; drop table payments"])
    async def test_a_malformed_hash_is_refused_without_asking_etherscan(self, eth, network, tx):
        assert outcome(await verify(eth, tx=tx)) == (False, HASH_INVALID, False)
        assert network.sent == []

    async def test_a_hash_in_capitals_is_looked_up_in_lower_case(self, eth, network):
        answer_receipt(network, receipt(transfer(STARTER_IN_TOKEN_UNITS)))
        answer_block(network)

        result = await verify(eth, tx=f"  0X{TX[2:].upper()} ")

        assert outcome(result) == (True, None, False)
        assert result.transaction_hash == TX

    async def test_every_request_goes_to_etherscan_v2_on_mainnet(self, eth, network):
        answer_receipt(network, receipt(transfer(STARTER_IN_TOKEN_UNITS)))
        answer_block(network)

        await verify(eth)

        assert len(network.requests) == 3
        for request in network.requests:
            assert (request.url.host, request.url.path, request.url.params["chainid"]) == (
                "api.etherscan.io",
                "/v2/api",
                "1",
            )


# ---------------------------------------------------------------------------
# Not checked yet: confirming again later may verify the payment
# ---------------------------------------------------------------------------


class TestNotCheckedYet:
    async def test_a_transaction_etherscan_does_not_show_yet(self, eth, network):
        answer_receipt(network, {"jsonrpc": "2.0", "id": 1, "result": None})

        assert outcome(await verify(eth)) == (False, NOT_FOUND_YET, True)

    @pytest.mark.parametrize(
        "answer",
        [
            {"status": "0", "message": "NOTOK", "result": "Max calls per sec rate limit reached (5/sec)"},
            {"status": "0", "message": "NOTOK", "result": "Missing/Invalid API Key"},
            {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "header not found"}},
            ["not", "an", "object"],
            {"status": "0", "message": "NOTOK"},
        ],
        ids=["rate-limited", "key-refused", "json-rpc-error", "unexpected-json", "no-result"],
    )
    async def test_an_answer_that_is_not_a_receipt(self, eth, network, answer):
        answer_receipt(network, httpx.Response(200, json=answer))

        result = await verify(eth)

        assert outcome(result) == (False, UNCHECKED, True)

    @pytest.mark.parametrize(
        ("answer", "level", "kind"),
        [
            (
                {"status": "0", "message": "NOTOK", "result": "Max calls per sec rate limit reached (5/sec)"},
                logging.WARNING,
                "a rate limit",
            ),
            (
                {"status": "0", "message": "NOTOK", "result": f"Missing/Invalid API Key {KEY}"},
                logging.ERROR,
                "its answer is about the API key",
            ),
            (
                {"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "header not found"}},
                logging.WARNING,
                "JSON-RPC error -32000",
            ),
            (
                {"jsonrpc": "2.0", "id": 1, "error": {"code": "header not found"}},
                logging.WARNING,
                "an answer of another kind",
            ),
            ({"status": "0", "message": "NOTOK"}, logging.WARNING, "an answer of another kind"),
            (["not", "an", "object"], logging.WARNING, "an answer of another kind"),
        ],
        ids=["rate-limited", "key-refused", "json-rpc-error", "no-code", "no-result", "unexpected-json"],
    )
    async def test_the_kind_of_etherscans_answer_is_logged_not_its_words(
        self, eth, network, caplog, answer, level, kind
    ):
        """
        Until 2026-12-14 only "NOTOK" was logged: a refused API key (after which no payment is
        checked) looked like a rate limit. Until 2026-12-24 the line had Etherscan's own words (BUG-711).
        (httpx's own request log, which shows the key in the URL, is at WARNING in the app: core/logging.py.)
        """
        caplog.set_level(logging.INFO, logger="services.payment.eth_service")
        answer_receipt(network, httpx.Response(200, json=answer))

        await verify(eth)

        [record] = [record for record in service_logs(caplog) if record.levelno >= logging.WARNING]
        assert (record.levelno, record.getMessage()) == (level, f"Etherscan did not give the receipt of {TX}: {kind}")
        assert KEY not in "\n".join(record.getMessage() for record in service_logs(caplog))

    @pytest.mark.parametrize(
        "response",
        [
            httpx.Response(502, text="<html>502 Bad Gateway</html>"),
            httpx.Response(200, text="<html>maintenance</html>"),
            httpx.ConnectError("[Errno 61] Connection refused"),
            httpx.ReadTimeout("timed out"),
        ],
        ids=["bad-gateway", "not-json", "connection-refused", "timeout"],
    )
    async def test_etherscan_cannot_be_reached(self, eth, network, response):
        answer_receipt(network, response)

        assert outcome(await verify(eth)) == (False, UNCHECKED, True)

    async def test_no_etherscan_key(self, eth, network):
        eth.api_key = ""

        assert outcome(await verify(eth)) == (False, NOT_CONFIGURED, True)
        assert network.sent == []

    async def test_the_block_lookups_failing_does_not_refuse_a_payment(self, eth, network):
        """Nor does it verify one, as it did until 2026-12-23: without the block's time and height it waits."""
        answer_receipt(network, receipt(transfer(STARTER_IN_TOKEN_UNITS)))
        answer_block(network)
        network.answer(
            "GET",
            etherscan(module="proxy", action="eth_blockNumber"),
            httpx.Response(200, json={"status": "0", "message": "NOTOK", "result": "rate limit"}),
        )

        without_height = await verify(eth)

        assert outcome(without_height) == (False, NOT_FINAL_YET, True)
        assert without_height.timestamp == datetime.fromtimestamp(BLOCK_TIME, tz=UTC)

        network.answer(
            "GET",
            etherscan(module="proxy", action="eth_getBlockByNumber", tag=hex(BLOCK), boolean="false"),
            httpx.ConnectError("refused"),
        )

        assert outcome(await verify(eth)) == (False, UNCHECKED, True)


# ---------------------------------------------------------------------------
# get_transaction_status (the base class's lookup without a payment)
# ---------------------------------------------------------------------------


class TestTransactionStatus:
    async def test_reports_the_first_mnee_transfer(self, eth, network):
        answer_receipt(network, receipt(transfer(5 * MNEE_IN_TOKEN_UNITS, to=SOMEONE_ELSE), transfer(1)))
        answer_block(network)

        result = await eth.get_transaction_status(TX)

        assert outcome(result) == (True, None, False)
        assert (result.to_address, result.amount_raw, result.amount) == (SOMEONE_ELSE, 5 * MNEE_IN_TOKEN_UNITS, "5.00")

    async def test_not_shown_yet(self, eth, network):
        answer_receipt(network, {"jsonrpc": "2.0", "id": 1, "result": None})

        assert outcome(await eth.get_transaction_status(TX)) == (False, NOT_FOUND_YET, True)


# ---------------------------------------------------------------------------
# EIP-55 (keccak-256, pure Python: no hashing library of the project computes it)
# ---------------------------------------------------------------------------

_RC = [
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
    0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
]  # fmt: skip
_ROTATIONS = [[0, 36, 3, 41, 18], [1, 44, 10, 45, 2], [62, 6, 43, 15, 61], [28, 55, 25, 21, 56], [27, 20, 39, 8, 14]]
_MASK = (1 << 64) - 1


def _rotl(value: int, shift: int) -> int:
    shift %= 64
    return ((value << shift) | (value >> (64 - shift))) & _MASK


def _keccak_f(state):
    for round_constant in _RC:
        c = [state[x][0] ^ state[x][1] ^ state[x][2] ^ state[x][3] ^ state[x][4] for x in range(5)]
        d = [c[(x - 1) % 5] ^ _rotl(c[(x + 1) % 5], 1) for x in range(5)]
        state = [[state[x][y] ^ d[x] for y in range(5)] for x in range(5)]
        b = [[0] * 5 for _ in range(5)]
        for x in range(5):
            for y in range(5):
                b[y][(2 * x + 3 * y) % 5] = _rotl(state[x][y], _ROTATIONS[x][y])
        state = [[b[x][y] ^ (~b[(x + 1) % 5][y] & b[(x + 2) % 5][y]) for y in range(5)] for x in range(5)]
        state[0][0] ^= round_constant
    return state


def keccak256(data: bytes) -> bytes:
    rate = 136
    message = bytearray(data) + b"\x01"
    message += b"\x00" * (-len(message) % rate)
    message[-1] |= 0x80
    state = [[0] * 5 for _ in range(5)]
    for offset in range(0, len(message), rate):
        for i in range(rate // 8):
            state[i % 5][i // 5] ^= int.from_bytes(message[offset + 8 * i : offset + 8 * i + 8], "little")
        state = _keccak_f(state)
    return b"".join(state[i % 5][i // 5].to_bytes(8, "little") for i in range(4))


def eip55(address: str) -> str:
    hex_address = address[2:].lower()
    digest = keccak256(hex_address.encode()).hex()
    return "0x" + "".join(
        c.upper() if c.isalpha() and int(digest[i], 16) >= 8 else c for i, c in enumerate(hex_address)
    )


def test_the_keccak_and_eip55_helpers_themselves():
    assert keccak256(b"").hex() == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    assert keccak256(b"Transfer(address,address,uint256)").hex() == TRANSFER_TOPIC[2:]
    for checksummed in ["0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed", "0xfB6916095ca1df60bB79Ce92cE3Ea74c37c5d359"]:
        assert eip55(checksummed.lower()) == checksummed
