"""
No MNEE payment on the BSV network activates a plan, because nothing can show that one paid
the plan's price (BUG-337).

MNEE on BSV is a 1Sat Ordinals token: the MNEE a transfer moves is written in the token's
inscription, not in the satoshi value of the transaction's outputs, and WhatsOnChain's
transaction data is all the BSV service reads. Until 2026-12-11 POST /payments/{id}/confirm
with network "bsv" passed a transaction that carried the payment's memo, sent dust to SSP's
address and the rest back to the sender: the check summed every output's satoshis (change
included) against the plan's price in MNEE base units, and asked only that some output pay
SSP's address. 0.05 BSV of change bought the Starter plan.

Now no BSV payment request is made (POST /payments/subscribe with network "bsv" answers 400;
"bsv" was also the schema's default until 2026-12-11, now "ethereum": auth-rv-6), no BSV
transaction is verified or even looked up, and the MNEE webhook, which only ever reports BSV
transfers, confirms no payment. Payments on Ethereum are verified on Etherscan: Transfer events
of the MNEE contract to SSP's address adding up to the payment's amount (auth-rv-1, 2026-12-11; see
test_r2b_payments_eth_verification.py).

Real routes (subscription.py and webhook.py, loaded from their files and mounted where the
payments package mounts them), real services, a real AsyncSession on SQLite, main.py's
handler for HTTPException; the network is replaced (conftest.network): WhatsOnChain answers
the transaction an attacker would send, so the old check would have passed it.
"""

import hashlib
import hmac
import importlib
import importlib.util
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from sqlmodel import SQLModel, select

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

PAYMENT_ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "payments"
BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL

SUBSCRIBE = "/api/v1/payments/subscribe"
WEBHOOK = "/api/v1/payments/webhook/mnee"

REFUSAL = (
    "MNEE payments on the BSV network are not accepted: ActualPrice cannot yet check how much "
    "MNEE a BSV transaction transfers. Please pay with MNEE on Ethereum."
)
WEBHOOK_NOT_AVAILABLE = "The MNEE webhook is not available."

SSP_BSV_ADDRESS = "1SspMneeWalletForTheTests7Kq"
SSP_ETH_ADDRESS = "0x" + "5" * 40
PAYER_ETH_ADDRESS = "0x" + "a" * 40
WEBHOOK_SECRET = "test-mnee-webhook-secret"

STARTER_PRICE = 2_900_000  # 29 MNEE in base units (5 decimals)
BSV_TXID = "b5" * 32
ETH_TXID = "0x" + "e7" * 32

WHATSONCHAIN = "https://api.whatsonchain.com/v1/bsv/main"
# auth-rv-1 (2026-12-11): Etherscan's API V2 (V1, https://api.etherscan.io/api, is retired), which
# needs a key; the MNEE contract the payments page pays (the address here had one character wrong);
# the token's 18 decimals.
ETHERSCAN = "https://api.etherscan.io/v2/api"
ETHERSCAN_KEY = "test-etherscan-key"
MNEE_CONTRACT = "0x8ccedbAe4916b79da7F3F612EfB2EB93A2bFD6cF"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
STARTER_IN_TOKEN_UNITS = 29 * 10**18
BLOCK = 21_000_000


# ---------------------------------------------------------------------------
# The application
# ---------------------------------------------------------------------------


def load_routes(name: str):
    """api/v1/routes/payments/<name>.py, loaded from its file (importing the package imports every router)."""
    spec = importlib.util.spec_from_file_location(f"bsv_refusal_{name}_routes", PAYMENT_ROUTES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def payment_routes(real_application_modules):
    return SimpleNamespace(subscription=load_routes("subscription"), webhook=load_routes("webhook"))


@pytest_asyncio.fixture
async def payments(sqlite):
    """The payments table, next to the tables conftest.sqlite creates."""
    payment = importlib.import_module("models.payment").Payment
    async with sqlite.engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all, tables=[payment.__table__])
    return payment


@pytest_asyncio.fixture
async def shop(payment_routes, payments, session_factory, db, tables, settings, monkeypatch):
    """
    The payment routes as the frontend calls them, for a signed-in merchant. SSP's wallets
    and the webhook secret are configured. `shop.client` is the merchant's client.
    """
    monkeypatch.setattr(settings, "SSP_MNEE_WALLET_ADDRESS", SSP_BSV_ADDRESS)
    monkeypatch.setattr(settings, "SSP_ETH_WALLET_ADDRESS", SSP_ETH_ADDRESS)
    monkeypatch.setattr(settings, "MNEE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setattr(settings, "WHATSONCHAIN_API_KEY", "")
    # The payment services are singletons that keep their HTTP client: every test starts
    # without one (a kept client would send to another test's network).
    services = importlib.import_module("services.payment")
    monkeypatch.setattr(services.bsv_payment_service, "_client", None)
    monkeypatch.setattr(services.ethereum_payment_service, "_client", None)
    monkeypatch.setattr(services.ethereum_payment_service, "api_key", ETHERSCAN_KEY)

    merchant = tables.User(email="merchant@example.com", hashed_password="not-used-here", is_active=True)
    db.add(merchant)
    await db.commit()
    db.expunge(merchant)  # what the routes get as the current user: loaded, and left alone by db.expire_all()

    app = FastAPI()
    app.add_exception_handler(HTTPException, importlib.import_module("core.exception_handlers").http_exception_handler)
    app.include_router(payment_routes.subscription.router, prefix="/api/v1/payments")
    app.include_router(payment_routes.webhook.router, prefix="/api/v1/payments")

    async def _get_session():
        async with session_factory() as session:
            yield session

    async def _get_current_user():
        return merchant

    app.dependency_overrides[importlib.import_module("db.session").get_session] = _get_session
    app.dependency_overrides[importlib.import_module("core.deps").get_current_user] = _get_current_user

    importlib.import_module("core.rate_limit").limiter.reset()  # another test's requests do not count
    client = _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND)
    yield SimpleNamespace(client=client, merchant=merchant)
    await client.aclose()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def pending_payment(db, payments, merchant, network: str):
    """A pending Starter payment as POST /subscribe stored it (a "bsv" one: made before the refusal)."""
    payment = payments(
        id=uuid4(),
        user_id=merchant.id,
        amount="29",
        amount_raw=STARTER_PRICE,
        payment_type="subscription",
        status="pending",
        metadata_json=json.dumps({"tier": "starter", "billing_cycle": "monthly", "network": network}),
    )
    db.add(payment)
    await db.commit()
    return payment


async def stored_payment(db, payments, payment_id):
    db.expire_all()
    return (await db.execute(select(payments).where(payments.id == payment_id))).scalar_one()


async def stored_payments(db, payments) -> list:
    db.expire_all()
    return list((await db.execute(select(payments))).scalars().all())


async def plans_of(db, tables, merchant) -> list[tuple[str, str]]:
    db.expire_all()
    owned = select(tables.Subscription).where(tables.Subscription.user_id == merchant.id)
    return [(row.tier, row.status) for row in (await db.execute(owned)).scalars()]


def api_error(response) -> tuple[int, dict]:
    """Status and body of an HTTPException as main.py answers it, its correlation id left out."""
    body = response.json()
    assert isinstance(body.pop("correlation_id"), str), body
    return response.status_code, body


def dust_payment(memo: str) -> dict:
    """
    WhatsOnChain's data for the transaction of BUG-337: the payment's memo, 546 sat to SSP's
    address, 0.05 BSV back to the sender. 5,000,546 sat >= 2,900,000, the Starter price in
    MNEE base units, so the old check passed it.
    """

    def output(value, address):
        return {"value": value, "scriptPubKey": {"asm": "OP_DUP OP_HASH160 ab OP_EQUALVERIFY", "addresses": [address]}}

    return {
        "txid": BSV_TXID,
        "confirmations": 6,
        "blockheight": 870_000,
        "time": 1_765_400_000,
        "vout": [
            output(0.00000546, SSP_BSV_ADDRESS),
            output(0.05, "1TheSendersOwnChangeAddress9x"),
            {"value": 0, "scriptPubKey": {"asm": "0 OP_RETURN " + memo.encode().hex()}},
        ],
    }


def etherscan(**params) -> str:
    return str(httpx.URL(ETHERSCAN, params={"chainid": "1", **params, "apikey": ETHERSCAN_KEY}))


def signed(document: dict, secret: str = WEBHOOK_SECRET) -> tuple[bytes, dict]:
    body = json.dumps(document).encode()
    return body, {"X-MNEE-Signature": hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()}


# ---------------------------------------------------------------------------
# Payment requests
# ---------------------------------------------------------------------------


class TestNoBsvPaymentRequestIsMade:
    async def test_subscribe(self, shop, db, payments):
        response = await shop.client.post(SUBSCRIBE, json={"tier": "starter", "network": "bsv"})

        assert api_error(response) == (400, {"detail": REFUSAL, "error": REFUSAL, "status_code": 400})
        assert await stored_payments(db, payments) == []

    # "the-default-network" was refused like "bsv" until 2026-12-11 (auth-rv-6): it is Ethereum now.
    @pytest.mark.parametrize(
        "sent",
        [{"tier": "starter", "network": "ethereum"}, {"tier": "starter"}],
        ids=["ethereum", "the-default-network"],
    )
    async def test_ethereum_is_offered_as_before(self, shop, db, payments, sent):
        response = await shop.client.post(SUBSCRIBE, json=sent)

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["network"], body["recipient_address"], body["currency"]) == ("ethereum", SSP_ETH_ADDRESS, "MNEE")
        # The plan's price and a reference of the request's own (2026-12-23)
        assert STARTER_PRICE < body["amount_raw"] < STARTER_PRICE + 1000
        assert body["network_options"] == ["ethereum"]
        stored = await stored_payments(db, payments)
        assert [(str(row.id), row.status, row.get_metadata()["network"]) for row in stored] == [
            (body["payment_id"], "pending", "ethereum")
        ]


# ---------------------------------------------------------------------------
# Confirmations
# ---------------------------------------------------------------------------


class TestNoBsvPaymentIsConfirmed:
    async def test_the_dust_payment_of_bug_337(self, shop, db, payments, tables, network):
        """A BSV payment requested before the refusal: its dust transaction is not even looked up."""
        payment = await pending_payment(db, payments, shop.merchant, network="bsv")
        memo = f"SSP-{str(payment.id)[:8]}"
        network.answer("GET", f"{WHATSONCHAIN}/tx/hash/{BSV_TXID}", httpx.Response(200, json=dust_payment(memo)))

        response = await shop.client.post(
            f"/api/v1/payments/{payment.id}/confirm", json={"transaction_hash": BSV_TXID, "network": "bsv"}
        )

        assert response.status_code == 200, response.text
        assert response.json() == {
            "success": False,
            "message": REFUSAL,
            "payment_id": str(payment.id),
            "payment_status": "pending",
            "subscription_tier": None,
            "subscription_status": None,
            "verified_on_chain": False,
        }
        assert network.sent == []
        stored = await stored_payment(db, payments, payment.id)
        assert (stored.status, stored.txid, stored.confirmed_at, stored.subscription_id) == (
            "pending",
            None,
            None,
            None,
        )
        assert await plans_of(db, tables, shop.merchant) == []

    @pytest.mark.parametrize("network_name", ["BSV", None], ids=["upper-case", "the-default-network"])
    async def test_any_spelling_of_bsv(self, shop, db, payments, tables, network, network_name):
        payment = await pending_payment(db, payments, shop.merchant, network="bsv")
        sent = {"transaction_hash": BSV_TXID, **({"network": network_name} if network_name else {})}

        response = await shop.client.post(f"/api/v1/payments/{payment.id}/confirm", json=sent)

        assert (response.status_code, response.json()["success"], response.json()["message"]) == (200, False, REFUSAL)
        assert network.sent == []
        assert (await stored_payment(db, payments, payment.id)).status == "pending"
        assert await plans_of(db, tables, shop.merchant) == []

    async def test_an_ethereum_payment_is_verified_and_activates_the_plan(self, shop, db, payments, tables, network):
        """
        The MNEE contract's Transfer to SSP's Ethereum address, of the plan's amount, on Etherscan.
        Until 2026-12-11 this sent 2,900,000 token units (0.0000000000029 MNEE) from the misspelt
        contract address, which is what the old check accepted (auth-rv-1).
        """
        payment = await pending_payment(db, payments, shop.merchant, network="ethereum")

        def padded(address):
            return "0x" + "0" * 24 + address[2:]

        receipt = {
            "result": {
                "status": "0x1",
                "blockNumber": hex(BLOCK),
                "logs": [
                    {
                        "address": MNEE_CONTRACT,
                        "topics": [TRANSFER_TOPIC, padded(PAYER_ETH_ADDRESS), padded(SSP_ETH_ADDRESS)],
                        "data": hex(STARTER_IN_TOKEN_UNITS),
                    }
                ],
            }
        }
        network.answer(
            "GET",
            etherscan(module="proxy", action="eth_getTransactionReceipt", txhash=ETH_TXID),
            httpx.Response(200, json=receipt),
        )
        network.answer(
            "GET",
            etherscan(module="proxy", action="eth_blockNumber"),
            httpx.Response(200, json={"result": hex(BLOCK + 12)}),
        )
        network.answer(
            "GET",
            etherscan(module="proxy", action="eth_getBlockByNumber", tag=hex(BLOCK), boolean="false"),
            httpx.Response(200, json={"result": {"timestamp": hex(int(time.time()))}}),
        )

        response = await shop.client.post(
            f"/api/v1/payments/{payment.id}/confirm", json={"transaction_hash": ETH_TXID, "network": "ethereum"}
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["success"], body["subscription_tier"], body["verified_on_chain"]) == (True, "starter", True)
        stored = await stored_payment(db, payments, payment.id)
        assert (stored.status, stored.txid, stored.from_address) == ("confirmed", ETH_TXID, PAYER_ETH_ADDRESS)
        assert await plans_of(db, tables, shop.merchant) == [("starter", "active")]


# ---------------------------------------------------------------------------
# The MNEE webhook
# ---------------------------------------------------------------------------


class TestTheMneeWebhookConfirmsNothing:
    """
    MNEE reports BSV transfers here. The route trusted the amount in the report, and checked
    the signature only when MNEE_WEBHOOK_SECRET was set (it is empty by default); it then
    failed on the Payment model (until 2026-12-11 every matching report answered 500).
    """

    @staticmethod
    def report(payment, **changes) -> dict:
        return {
            "transaction_id": BSV_TXID,
            "from_address": "1TheSendersOwnChangeAddress9x",
            "to_address": SSP_BSV_ADDRESS,
            "amount": "29.00",
            "amount_raw": STARTER_PRICE,
            "memo": f"SSP-{str(payment.id)[:8]}",
            "confirmations": 6,
            **changes,
        }

    @pytest.mark.parametrize("network_of_the_payment", ["bsv", "ethereum"])
    async def test_a_signed_report_for_a_pending_payment(self, shop, db, payments, tables, network_of_the_payment):
        payment = await pending_payment(db, payments, shop.merchant, network=network_of_the_payment)
        body, headers = signed(self.report(payment))

        response = await shop.client.post(WEBHOOK, content=body, headers=headers)

        assert (response.status_code, response.json()) == (200, {"success": False, "message": REFUSAL})
        stored = await stored_payment(db, payments, payment.id)
        assert (stored.status, stored.txid, stored.subscription_id) == ("pending", None, None)
        assert await plans_of(db, tables, shop.merchant) == []

    @pytest.mark.parametrize("secret", ["", "  "], ids=["empty", "blank"])
    async def test_every_report_is_refused_while_no_secret_is_configured(
        self, shop, db, payments, settings, monkeypatch, caplog, secret
    ):
        """
        Until 2026-12-23 a report was then read without a signature. Anybody can sign with an empty
        secret, so not even a signed one is read; the log names the setting, and nothing of the report.
        """
        monkeypatch.setattr(settings, "MNEE_WEBHOOK_SECRET", secret)
        payment = await pending_payment(db, payments, shop.merchant, network="bsv")
        body, headers = signed(self.report(payment), secret)
        caplog.set_level(logging.WARNING)

        unsigned = await shop.client.post(WEBHOOK, content=body)
        response = await shop.client.post(WEBHOOK, content=body, headers=headers)

        for answered in (unsigned, response):
            assert (answered.status_code, answered.json()) == (503, {"detail": WEBHOOK_NOT_AVAILABLE})
        assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
            ("WARNING", "Refused an MNEE webhook report: MNEE_WEBHOOK_SECRET is not set (answered 503)")
        ] * 2
        assert (await stored_payment(db, payments, payment.id)).status == "pending"

    @pytest.mark.parametrize("signature", ["0" * 64, "é".encode() * 32], ids=["wrong", "not ascii"])
    async def test_a_report_with_a_wrong_signature_is_still_refused(self, shop, db, payments, signature):
        payment = await pending_payment(db, payments, shop.merchant, network="bsv")
        body, _ = signed(self.report(payment))

        response = await shop.client.post(WEBHOOK, content=body, headers={"X-MNEE-Signature": signature})

        assert api_error(response) == (
            401,
            {"detail": "Invalid webhook signature", "error": "Invalid webhook signature", "status_code": 401},
        )
        assert (await stored_payment(db, payments, payment.id)).status == "pending"

    async def test_a_report_of_another_payment_is_ignored_as_before(self, shop):
        body, headers = signed(
            {
                "transaction_id": BSV_TXID,
                "from_address": "1Someone",
                "to_address": "1SomeoneElse",
                "amount": "1.00",
                "amount_raw": 100_000,
                "memo": "rent for March",
            }
        )

        response = await shop.client.post(WEBHOOK, content=body, headers=headers)

        assert (response.status_code, response.json()) == (
            200,
            {"success": True, "message": "Ignored: not SSP payment"},
        )
