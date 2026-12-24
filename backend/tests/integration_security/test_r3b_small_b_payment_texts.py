"""
What POST /payments/subscribe and the MNEE webhook tell a caller when they refuse (round 3b, step
small-b, 2026-12-21).

  * subscribe passed every ValueError of SubscriptionService.create_subscription_payment to the
    client as a 400 with its text. Without a receiving wallet address that text named a setting
    ("Ethereum payments not configured. Please set SSP_ETH_WALLET_ADDRESS environment
    variable."); without an Etherscan key a payment request was made that no transaction could
    ever confirm. Decided: when payments cannot work (no receiving wallet address or one that is
    not exactly an Ethereum address, or no Etherscan key), the answer is 503 "Payments are not
    available right now. Please contact support.", the log (ERROR) names the settings, the empty
    ones (missing_settings) apart from an unusable one (invalid_settings), and never a value, and
    no payment request is made. The refusals written for the merchant keep their texts (the free
    plan, BSV); any other refusal (an unknown plan) answers a fixed text instead of echoing the
    request.
  * the webhook answered an unreadable payload with "Invalid payload: <pydantic's text>", which
    quotes the payload back. It answers "Invalid payload" and logs the error's type.

Real routes (subscription.py and webhook.py, loaded from their files and mounted where the
payments package mounts them), real services, a real AsyncSession on SQLite, main.py's handler
for HTTPException. Nothing leaves the process: no request needs the network.
"""

import hashlib
import hmac
import importlib
import importlib.util
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
import structlog
from fastapi import FastAPI, HTTPException
from sqlmodel import SQLModel, select

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

PAYMENT_ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "payments"
BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL

SUBSCRIBE = "/api/v1/payments/subscribe"
WEBHOOK = "/api/v1/payments/webhook/mnee"

NOT_AVAILABLE = "Payments are not available right now. Please contact support."
UNKNOWN_PLAN = "Unknown plan. Choose one of: starter, professional, enterprise."
FREE_PLAN = "Free tier doesn't require payment"
BSV_REFUSAL = (
    "MNEE payments on the BSV network are not accepted: ActualPrice cannot yet check how much "
    "MNEE a BSV transaction transfers. Please pay with MNEE on Ethereum."
)

SSP_ETH_ADDRESS = "0x5B38Da6a701c568545dCfcB03FcB875f56beddC4"  # EIP-55 mixed case: accepted as it is
SSP_BSV_ADDRESS = "1SspMneeWalletForTheTests7Kq"
ETHERSCAN_KEY = "etherscan-key-SECRET-7Q2"
WEBHOOK_SECRET = "test-mnee-webhook-secret"
STARTER_PRICE = 2_900_000  # 29 MNEE in base units (5 decimals)


def load_routes(name: str):
    """api/v1/routes/payments/<name>.py, loaded from its file (importing the package imports every router)."""
    spec = importlib.util.spec_from_file_location(f"r3b_small_b_{name}_routes", PAYMENT_ROUTES / f"{name}.py")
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
    The payment routes for a signed-in merchant. Payments are configured (a wallet address, an
    Etherscan key, the webhook secret) until a test takes something away.
    """
    monkeypatch.setattr(settings, "SSP_MNEE_WALLET_ADDRESS", SSP_BSV_ADDRESS)
    monkeypatch.setattr(settings, "SSP_ETH_WALLET_ADDRESS", SSP_ETH_ADDRESS)
    monkeypatch.setattr(settings, "MNEE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    services = importlib.import_module("services.payment")
    monkeypatch.setattr(services.ethereum_payment_service, "_client", None)
    monkeypatch.setattr(services.ethereum_payment_service, "api_key", ETHERSCAN_KEY)
    monkeypatch.setattr(services.bsv_payment_service, "_client", None)

    merchant = tables.User(email="merchant@example.com", hashed_password="not-used-here", is_active=True)
    db.add(merchant)
    await db.commit()
    db.expunge(merchant)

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
    yield SimpleNamespace(client=client, merchant=merchant, settings=settings, eth=services.ethereum_payment_service)
    await client.aclose()


async def stored_payments(db, payments) -> list:
    db.expire_all()
    return list((await db.execute(select(payments))).scalars().all())


def api_error(response) -> tuple[int, dict]:
    """Status and body of an HTTPException as main.py answers it, its correlation id left out."""
    body = response.json()
    assert isinstance(body, dict) and isinstance(body.pop("correlation_id", None), str), (response.status_code, body)
    return response.status_code, body


def refused(status: int, text: str) -> tuple[int, dict]:
    return status, {"detail": text, "error": text, "status_code": status}


def refusals(logged: list[dict]) -> list[tuple]:
    """The route's own log lines about a payment request it refused: (event, level, the settings it names)."""
    return [
        (
            entry["event"],
            entry["log_level"],
            {key: names for key, names in entry.items() if key.endswith("_settings")},
        )
        for entry in logged
        if entry["event"].startswith("Payment request refused")
    ]


def not_configured(**settings_named: list[str]) -> list[tuple]:
    """The one log line of a 503: ERROR, naming the settings under missing_settings and invalid_settings."""
    return [("Payment request refused: payments are not configured", "error", settings_named)]


# ---------------------------------------------------------------------------
# Payments that cannot work
# ---------------------------------------------------------------------------


class TestWhenPaymentsAreNotConfigured:
    @pytest.mark.parametrize(
        ("wallet", "named_as"),
        [
            pytest.param("", "missing_settings", id="empty"),
            pytest.param("   ", "missing_settings", id="blank"),
            pytest.param("not-an-ethereum-address", "invalid_settings", id="text"),
            pytest.param("0x" + "5" * 39, "invalid_settings", id="39-digits"),
            pytest.param("0x" + "g" * 40, "invalid_settings", id="not-hex"),
            pytest.param(f" {SSP_ETH_ADDRESS} ", "invalid_settings", id="spaces-around-it"),
            pytest.param(f"{SSP_ETH_ADDRESS}\n", "invalid_settings", id="line-end-after-it"),
        ],
    )
    async def test_without_a_usable_wallet_address_nothing_is_requested(
        self, shop, db, payments, monkeypatch, wallet, named_as
    ):
        """
        The payments page gets the setting as it is, and its wallet step takes nothing but the
        address itself (viem's isAddress, frontend/lib/web3/useMNEE.ts): with a space or a line
        end around it (pasted into the server's variables), the request could never be paid.
        """
        monkeypatch.setattr(shop.settings, "SSP_ETH_WALLET_ADDRESS", wallet)

        with structlog.testing.capture_logs() as logged:
            response = await shop.client.post(SUBSCRIBE, json={"tier": "starter"})

        assert api_error(response) == refused(503, NOT_AVAILABLE)
        assert "SSP_ETH_WALLET_ADDRESS" not in response.text
        assert await stored_payments(db, payments) == []
        assert refusals(logged) == not_configured(**{named_as: ["SSP_ETH_WALLET_ADDRESS"]})
        if wallet.strip():
            assert wallet.strip() not in repr(logged)

    @pytest.mark.parametrize("key", ["", "  ", "\n"], ids=["empty", "blank", "line-end"])
    async def test_without_an_etherscan_key_nothing_is_requested(self, shop, db, payments, monkeypatch, key):
        """Before 2026-12-21 the request was made: a payment no transaction could ever confirm."""
        monkeypatch.setattr(shop.eth, "api_key", key)

        with structlog.testing.capture_logs() as logged:
            response = await shop.client.post(SUBSCRIBE, json={"tier": "starter"})

        assert api_error(response) == refused(503, NOT_AVAILABLE)
        assert await stored_payments(db, payments) == []
        assert refusals(logged) == not_configured(missing_settings=["ETHERSCAN_API_KEY"])
        assert SSP_ETH_ADDRESS not in repr(logged) and SSP_ETH_ADDRESS.lower() not in repr(logged)

    async def test_without_either_both_are_named_in_the_log(self, shop, db, payments, monkeypatch):
        monkeypatch.setattr(shop.settings, "SSP_ETH_WALLET_ADDRESS", "")
        monkeypatch.setattr(shop.eth, "api_key", "")

        with structlog.testing.capture_logs() as logged:
            response = await shop.client.post(SUBSCRIBE, json={"tier": "professional", "billing_cycle": "yearly"})

        assert api_error(response) == refused(503, NOT_AVAILABLE)
        assert await stored_payments(db, payments) == []
        assert refusals(logged) == not_configured(missing_settings=["SSP_ETH_WALLET_ADDRESS", "ETHERSCAN_API_KEY"])

    async def test_an_unusable_address_and_a_missing_key_are_named_apart(self, shop, db, payments, monkeypatch):
        """Someone who reads the log knows which variable to set and which one to correct."""
        monkeypatch.setattr(shop.settings, "SSP_ETH_WALLET_ADDRESS", SSP_ETH_ADDRESS[:-1])
        monkeypatch.setattr(shop.eth, "api_key", "")

        with structlog.testing.capture_logs() as logged:
            response = await shop.client.post(SUBSCRIBE, json={"tier": "starter"})

        assert api_error(response) == refused(503, NOT_AVAILABLE)
        assert await stored_payments(db, payments) == []
        assert refusals(logged) == not_configured(
            missing_settings=["ETHERSCAN_API_KEY"], invalid_settings=["SSP_ETH_WALLET_ADDRESS"]
        )
        assert SSP_ETH_ADDRESS[:-1] not in repr(logged)

    async def test_a_bsv_request_keeps_its_own_refusal(self, shop, db, payments, monkeypatch):
        monkeypatch.setattr(shop.settings, "SSP_ETH_WALLET_ADDRESS", "")
        monkeypatch.setattr(shop.eth, "api_key", "")

        response = await shop.client.post(SUBSCRIBE, json={"tier": "starter", "network": "bsv"})

        assert api_error(response) == refused(400, BSV_REFUSAL)
        assert await stored_payments(db, payments) == []

    @pytest.mark.parametrize(("tier", "text"), [("free", FREE_PLAN), ("gold", UNKNOWN_PLAN)])
    async def test_a_tier_nobody_pays_for_keeps_its_own_refusal(self, shop, db, payments, monkeypatch, tier, text):
        """No payment is asked for such a tier: a missing setting is neither its answer nor an ERROR in the log."""
        monkeypatch.setattr(shop.settings, "SSP_ETH_WALLET_ADDRESS", "")
        monkeypatch.setattr(shop.eth, "api_key", "")

        with structlog.testing.capture_logs() as logged:
            response = await shop.client.post(SUBSCRIBE, json={"tier": tier})

        assert api_error(response) == refused(400, text)
        assert await stored_payments(db, payments) == []
        assert [level for _, level, _ in refusals(logged) if level == "error"] == []

    async def test_when_configured_the_request_is_made_as_before(self, shop, db, payments):
        response = await shop.client.post(SUBSCRIBE, json={"tier": "starter"})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["network"], body["recipient_address"]) == ("ethereum", SSP_ETH_ADDRESS)
        # The plan's price and a reference of the request's own (2026-12-23)
        assert STARTER_PRICE < body["amount_raw"] < STARTER_PRICE + 1000
        assert [str(row.id) for row in await stored_payments(db, payments)] == [body["payment_id"]]


# ---------------------------------------------------------------------------
# The other refusals
# ---------------------------------------------------------------------------


class TestRefusedRequests:
    @pytest.mark.parametrize("tier", ["gold", "STARTER", "starter<script>alert(1)</script>", ""])
    async def test_an_unknown_plan_answers_a_fixed_text(self, shop, db, payments, tier):
        with structlog.testing.capture_logs() as logged:
            response = await shop.client.post(SUBSCRIBE, json={"tier": tier})

        assert api_error(response) == refused(400, UNKNOWN_PLAN)
        assert "<script>" not in response.text and "Must be one of" not in response.text
        assert await stored_payments(db, payments) == []
        assert [
            (entry["event"], entry["log_level"], entry.get("error_type"))
            for entry in logged
            if entry["event"].startswith("Payment request refused")
        ] == [("Payment request refused", "warning", "ValueError")]

    async def test_the_free_plan_keeps_its_text(self, shop, db, payments):
        response = await shop.client.post(SUBSCRIBE, json={"tier": "free"})

        assert api_error(response) == refused(400, FREE_PLAN)
        assert await stored_payments(db, payments) == []


# ---------------------------------------------------------------------------
# The MNEE webhook
# ---------------------------------------------------------------------------


def signed(body: bytes) -> dict[str, str]:
    signature = hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return {"X-MNEE-Signature": signature, "Content-Type": "application/json"}


class TestTheMneeWebhook:
    @pytest.mark.parametrize(
        "body",
        [
            json.dumps({"transaction_id": "tx-SECRET-1", "amount": "SECRET-2", "memo": "SSP-SECRET-3"}).encode(),
            b"<not json at all: SECRET-4>",
        ],
        ids=["fields-missing", "not-json"],
    )
    async def test_an_unreadable_payload_answers_a_fixed_text(self, shop, caplog, body):
        with caplog.at_level(logging.DEBUG):
            response = await shop.client.post(WEBHOOK, content=body, headers=signed(body))

        assert api_error(response) == refused(400, "Invalid payload")
        assert "SECRET" not in response.text
        assert "SECRET" not in caplog.text
        assert "ValidationError" in caplog.text

    async def test_a_readable_report_is_still_refused_as_before(self, shop):
        body = json.dumps(
            {
                "transaction_id": "a" * 64,
                "from_address": "1Payer",
                "to_address": SSP_BSV_ADDRESS,
                "amount": "29",
                "amount_raw": STARTER_PRICE,
                "memo": "SSP-12345678",
            }
        ).encode()

        response = await shop.client.post(WEBHOOK, content=body, headers=signed(body))

        assert response.status_code == 200
        assert response.json() == {"success": False, "message": BSV_REFUSAL}
