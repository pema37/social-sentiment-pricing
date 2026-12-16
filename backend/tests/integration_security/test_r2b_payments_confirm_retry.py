"""
POST /api/v1/payments/{id}/confirm can be repeated until the transaction is verified, activates the
plan once, and gives up when Etherscan still does not show the transaction 24 hours after the
payment began to wait for it (auth-rv-3); the network of a payment defaults to Ethereum, the only
one accepted (auth-rv-6).

Until 2026-12-11 a first confirmation that could not verify the transaction (Etherscan did not show
it yet, or answered a rate limit) left the payment "processing" for good, with the transaction
stored in the unique txid column, and answered a message holding the verifier's error text; the
route answered 404 whenever that text contained "not found". Nothing verified the payment again.
The schemas defaulted the network to "bsv", which is always refused.

The answers of the confirm route (HTTP 200 unless stated):
  * 404 {"detail": "Payment not found"}: no such payment for this merchant.
  * success true, payment_status "confirmed", subscription_tier/_status: verified now, plan active;
    or confirmed earlier with the same transaction (ALREADY_CONFIRMED_WITH_IT).
  * success false, payment_status "processing", message PENDING: not verified yet; confirm again
    later with the same transaction hash.
  * success false, payment_status "failed": the transaction it waited for was refused, or
    Etherscan still did not show it 24 hours after the payment began to wait for it.
  * success false, payment_status "pending": the transaction given cannot pay it (refused, used
    or awaited by another payment, malformed, another network); nothing changed, another
    transaction may still pay it.
  * success false, payment_status "confirmed", "Payment already confirmed": confirmed with
    another transaction; nothing changes.

Real routes (subscription.py loaded from its file), real services, a real AsyncSession on SQLite,
main.py's HTTPException handler; Etherscan is replaced (conftest.network).
"""

import importlib
import importlib.util
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from sqlalchemy.dialects import postgresql
from sqlmodel import SQLModel, select

_REAL_ASYNC_CLIENT = httpx.AsyncClient

PAYMENT_ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "payments"
BACKEND = "https://api.actualprice.test"
SUBSCRIBE = "/api/v1/payments/subscribe"

ETHERSCAN_V2 = "https://api.etherscan.io/v2/api"
KEY = "test-etherscan-key"
MNEE = "0x8ccedbAe4916b79da7F3F612EfB2EB93A2bFD6cF"
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

SSP_ETH_ADDRESS = "0x" + "5b" * 20
SSP_BSV_ADDRESS = "1SspMneeWalletForTheTests7Kq"
PAYER = "0x" + "a" * 40
SOMEONE_ELSE = "0x" + "c" * 40
TX = "0x" + "e7" * 32
OTHER_TX = "0x" + "d4" * 32
BLOCK = 21_000_000

STARTER_PRICE = 2_900_000  # 29 MNEE as Payment.amount_raw stores it (10**-5 MNEE)
STARTER_IN_TOKEN_UNITS = 29 * 10**18  # the same in the ERC-20's units (18 decimals)

PENDING = "Payment not confirmed yet. Try again in a few minutes."
NOT_VERIFIED_IN_TIME = (
    "The transaction was not found on Ethereum within 24 hours, so this payment is marked failed. "
    "If you sent MNEE for it, contact support with the transaction hash."
)
ALREADY_USED = "This transaction has already been used to confirm another payment."
IN_USE = "This transaction is already being used to confirm another payment."
ALREADY_CONFIRMED_WITH_IT = "This payment is already confirmed with this transaction."
WAITS_FOR_ANOTHER = "This payment is being verified with another transaction. Confirm it with that transaction's hash."
NETWORK_NOT_ACCEPTED = "Payments are accepted on Ethereum only."
AMOUNT_TOO_LOW = "The transaction sends less MNEE than the plan's price."
WRONG_RECIPIENT = "The transaction does not send MNEE to ActualPrice's payment address."
HASH_INVALID = "This is not an Ethereum transaction hash: 0x followed by 64 hexadecimal characters."
BSV_REFUSAL = (
    "MNEE payments on the BSV network are not accepted: ActualPrice cannot yet check how much "
    "MNEE a BSV transaction transfers. Please pay with MNEE on Ethereum."
)


# ---------------------------------------------------------------------------
# The application
# ---------------------------------------------------------------------------


def load_routes(name: str):
    spec = importlib.util.spec_from_file_location(f"r2b_payments_{name}_routes", PAYMENT_ROUTES / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def subscription_routes(real_application_modules):
    return load_routes("subscription")


@pytest_asyncio.fixture
async def payments(sqlite):
    payment = importlib.import_module("models.payment").Payment
    async with sqlite.engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all, tables=[payment.__table__])
    return payment


@pytest_asyncio.fixture
async def shop(subscription_routes, payments, session_factory, db, tables, settings, monkeypatch):
    """The payment routes for a signed-in merchant; SSP's wallets and an Etherscan key are configured."""
    monkeypatch.setattr(settings, "SSP_MNEE_WALLET_ADDRESS", SSP_BSV_ADDRESS)
    monkeypatch.setattr(settings, "SSP_ETH_WALLET_ADDRESS", SSP_ETH_ADDRESS)
    services = importlib.import_module("services.payment")
    monkeypatch.setattr(services.ethereum_payment_service, "_client", None)
    monkeypatch.setattr(services.ethereum_payment_service, "api_key", KEY)
    monkeypatch.setattr(services.bsv_payment_service, "_client", None)

    merchant = tables.User(email="merchant@example.com", hashed_password="not-used-here", is_active=True)
    other = tables.User(email="other@example.com", hashed_password="not-used-here", is_active=True)
    db.add_all([merchant, other])
    await db.commit()
    db.expunge(merchant)
    db.expunge(other)

    app = FastAPI()
    app.add_exception_handler(HTTPException, importlib.import_module("core.exception_handlers").http_exception_handler)
    app.include_router(subscription_routes.router, prefix="/api/v1/payments")

    async def _get_session():
        async with session_factory() as session:
            yield session

    async def _get_current_user():
        return merchant

    app.dependency_overrides[importlib.import_module("db.session").get_session] = _get_session
    app.dependency_overrides[importlib.import_module("core.deps").get_current_user] = _get_current_user

    client = _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND)
    yield SimpleNamespace(client=client, merchant=merchant, other=other, app=app)
    await client.aclose()
    await services.ethereum_payment_service.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def a_payment(
    db,
    payments,
    owner,
    *,
    status="pending",
    network="ethereum",
    age=timedelta(0),
    updated=None,
    waiting=None,
    txid=None,
    **meta,
):
    """
    A Starter payment as POST /subscribe stored it, `age` ago, last updated `updated` ago (default:
    when it was stored); `waiting`: it began to wait for its transaction that long ago (metadata
    "awaiting_since", as a confirmation that could not check the transaction writes it). `meta`
    adds to its metadata_json. Returned detached: what was stored, whatever `stored` reads
    afterwards (expire_all).
    """
    now = datetime.now(UTC)
    if waiting is not None:
        meta["awaiting_since"] = (now - waiting).isoformat()
    payment = payments(
        id=uuid4(),
        user_id=owner.id,
        amount="29",
        amount_raw=STARTER_PRICE,
        payment_type="subscription",
        status=status,
        txid=txid,
        created_at=now - age,
        updated_at=now - (age if updated is None else updated),
        metadata_json=json.dumps({"tier": "starter", "billing_cycle": "monthly", "network": network, **meta}),
    )
    db.add(payment)
    await db.commit()
    db.expunge(payment)
    return payment


async def stored(db, payments, payment_id):
    db.expire_all()
    return (await db.execute(select(payments).where(payments.id == payment_id))).scalar_one()


async def plans_of(db, tables, merchant) -> list:
    db.expire_all()
    owned = select(tables.Subscription).where(tables.Subscription.user_id == merchant.id)
    return list((await db.execute(owned)).scalars())


def awaiting_since(row) -> datetime:
    """When the stored payment began to wait for its transaction (its metadata's "awaiting_since")."""
    return datetime.fromisoformat(row.get_metadata()["awaiting_since"])


def logged(caplog, level=logging.ERROR) -> str:
    return "\n".join(record.getMessage() for record in caplog.records if record.levelno >= level)


def etherscan(**params) -> str:
    return str(httpx.URL(ETHERSCAN_V2, params={"chainid": "1", **params, "apikey": KEY}))


def receipt_url(tx: str = TX) -> str:
    return etherscan(module="proxy", action="eth_getTransactionReceipt", txhash=tx)


def topic(address: str) -> str:
    return "0x" + "0" * 24 + address[2:].lower()


def receipt(amount: int = STARTER_IN_TOKEN_UNITS, to: str = SSP_ETH_ADDRESS) -> dict:
    log = {
        "address": MNEE.lower(),
        "topics": [TRANSFER_TOPIC, topic(PAYER), topic(to)],
        "data": "0x" + format(amount, "064x"),
        "removed": False,
    }
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {"transactionHash": TX, "status": "0x1", "blockNumber": hex(BLOCK), "logs": [log]},
    }


NOT_SHOWN_YET = {"jsonrpc": "2.0", "id": 1, "result": None}
RATE_LIMITED = {"status": "0", "message": "NOTOK", "result": "Max calls per sec rate limit reached (5/sec)"}


def etherscan_answers(network, *receipts, tx: str = TX) -> None:
    """Etherscan answers the receipt of `tx` with each of `receipts` in turn (the last one repeats)."""
    answers = list(receipts)

    def next_answer(_request):
        body = answers.pop(0) if len(answers) > 1 else answers[0]
        return httpx.Response(200, json=body)

    network.answer("GET", receipt_url(tx), next_answer)
    network.answer(
        "GET",
        etherscan(module="proxy", action="eth_blockNumber"),
        httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": hex(BLOCK + 12)}),
    )
    network.answer(
        "GET",
        etherscan(module="proxy", action="eth_getBlockByNumber", tag=hex(BLOCK), boolean="false"),
        httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"timestamp": hex(1_765_400_000)}}),
    )


def receipt_lookups(network, tx: str = TX) -> int:
    return network.sent.count(("GET", receipt_url(tx)))


async def confirm(shop, payment_id, tx: str = TX, **body):
    response = await shop.client.post(
        f"/api/v1/payments/{payment_id}/confirm", json={"transaction_hash": tx, "network": "ethereum", **body}
    )
    assert response.status_code == 200, response.text
    return response.json()


def answer(success, message, payment, status, tier=None, plan_status=None):
    return {
        "success": success,
        "message": message,
        "payment_id": str(payment.id),
        "payment_status": status,
        "subscription_tier": tier,
        "subscription_status": plan_status,
        "verified_on_chain": success,
    }


# ---------------------------------------------------------------------------
# A transaction Etherscan does not show yet
# ---------------------------------------------------------------------------


class TestATransactionNotVerifiedYet:
    async def test_the_payment_waits_as_processing(self, shop, db, payments, tables, network):
        payment = await a_payment(db, payments, shop.merchant)
        etherscan_answers(network, NOT_SHOWN_YET)

        body = await confirm(shop, payment.id)

        assert body == answer(False, PENDING, payment, "processing")
        row = await stored(db, payments, payment.id)
        assert (row.status, row.txid, row.confirmed_at, row.error_message) == ("processing", None, None, None)
        assert row.get_metadata()["transaction_hash"] == TX
        assert abs(datetime.now(UTC) - awaiting_since(row)) < timedelta(minutes=5)
        assert await plans_of(db, tables, shop.merchant) == []

    async def test_etherscans_own_text_is_not_passed_on(self, shop, db, payments, network):
        payment = await a_payment(db, payments, shop.merchant)
        etherscan_answers(network, RATE_LIMITED)

        body = await confirm(shop, payment.id)

        assert body == answer(False, PENDING, payment, "processing")

    async def test_confirming_again_with_the_same_hash_activates_the_plan_once(
        self, shop, db, payments, tables, network
    ):
        payment = await a_payment(db, payments, shop.merchant)
        etherscan_answers(network, NOT_SHOWN_YET, NOT_SHOWN_YET, receipt())

        assert (await confirm(shop, payment.id))["payment_status"] == "processing"
        assert (await confirm(shop, payment.id))["payment_status"] == "processing"
        confirmed = await confirm(shop, payment.id)

        assert confirmed == answer(
            True,
            "Payment confirmed! Your Starter subscription is now active.",
            payment,
            "confirmed",
            "starter",
            "active",
        )
        row = await stored(db, payments, payment.id)
        assert (row.status, row.txid, row.from_address) == ("confirmed", TX, PAYER)
        assert row.confirmed_at is not None
        paid_plan = row.subscription_id
        [plan] = await plans_of(db, tables, shop.merchant)
        assert (plan.tier, plan.status, paid_plan) == ("starter", "active", plan.id)
        period = (plan.current_period_start, plan.current_period_end)

        # The answer to the confirmation was lost (a timeout): the page confirms the same
        # transaction again. Until 2026-12-14 that answered success false, "Payment already
        # confirmed", which the page showed as "Payment not confirmed" while the plan was active.
        again = await confirm(shop, payment.id, tx="0X" + TX[2:].upper())

        assert again == answer(True, ALREADY_CONFIRMED_WITH_IT, payment, "confirmed", "starter", "active")
        [plan] = await plans_of(db, tables, shop.merchant)
        assert (plan.current_period_start, plan.current_period_end) == period
        assert receipt_lookups(network) == 3

    async def test_a_confirmed_payment_and_another_transaction(self, shop, db, payments, tables, network):
        """Nothing changes, and nothing is looked up: the payment was confirmed by another transaction."""
        payment = await a_payment(db, payments, shop.merchant, status="confirmed", txid=TX)

        body = await confirm(shop, payment.id, tx=OTHER_TX)

        assert body == answer(False, "Payment already confirmed", payment, "confirmed")
        assert network.sent == []
        assert await plans_of(db, tables, shop.merchant) == []

    async def test_another_hash_is_refused_while_it_waits(self, shop, db, payments, network):
        payment = await a_payment(db, payments, shop.merchant)
        etherscan_answers(network, NOT_SHOWN_YET)
        await confirm(shop, payment.id)

        body = await confirm(shop, payment.id, tx=OTHER_TX)

        assert body == answer(False, WAITS_FOR_ANOTHER, payment, "processing")
        assert receipt_lookups(network, OTHER_TX) == 0
        row = await stored(db, payments, payment.id)
        assert (row.status, row.get_metadata()["transaction_hash"]) == ("processing", TX)

    async def test_the_payment_shows_the_transaction_it_waits_for(self, shop, db, payments, network):
        payment = await a_payment(db, payments, shop.merchant)
        etherscan_answers(network, NOT_SHOWN_YET)
        await confirm(shop, payment.id)

        shown = (await shop.client.get(f"/api/v1/payments/{payment.id}")).json()
        [listed] = (await shop.client.get("/api/v1/payments/history")).json()["payments"]

        assert (shown["status"], shown["transaction_hash"]) == ("processing", TX)
        assert (listed["id"], listed["status"], listed["transaction_hash"]) == (str(payment.id), "processing", TX)

    async def test_a_payment_shows_its_network(self, shop, db, payments):
        """
        The payments page links a transaction to the explorer of its network (PaymentInfo.network);
        until 2026-12-14 the network was never filled in, so no link was shown.
        """
        on_ethereum = await a_payment(db, payments, shop.merchant, status="confirmed", txid=TX)
        on_bsv = await a_payment(db, payments, shop.merchant, network="BSV", age=timedelta(days=30))

        shown = (await shop.client.get(f"/api/v1/payments/{on_ethereum.id}")).json()
        listed = (await shop.client.get("/api/v1/payments/history")).json()["payments"]

        assert (shown["transaction_hash"], shown["network"]) == (TX, "ethereum")
        assert [(entry["id"], entry["network"]) for entry in listed] == [
            (str(on_ethereum.id), "ethereum"),
            (str(on_bsv.id), "bsv"),
        ]

    async def test_a_payment_left_processing_by_the_old_code(self, shop, db, payments, tables, network):
        """Its transaction is in the unique txid column: it moves to the metadata, the payment still waits."""
        payment = await a_payment(db, payments, shop.merchant, status="processing", txid=TX)
        etherscan_answers(network, NOT_SHOWN_YET, receipt())

        assert await confirm(shop, payment.id) == answer(False, PENDING, payment, "processing")
        row = await stored(db, payments, payment.id)
        assert (row.txid, row.get_metadata()["transaction_hash"]) == (None, TX)

        assert (await confirm(shop, payment.id))["success"] is True
        assert [plan.tier for plan in await plans_of(db, tables, shop.merchant)] == ["starter"]


# ---------------------------------------------------------------------------
# 24 hours after the payment request
# ---------------------------------------------------------------------------


class TestTheTwentyFourHourBound:
    """
    A payment waits 24 hours for its transaction, counted from the confirmation that first could
    not check it, and only Etherscan's answer that it does not know the transaction ends the wait.

    Until 2026-12-14 the 24 hours counted from the payment request, and any answer that did not
    verify the transaction then failed the payment for good: a rate limit, an Etherscan outage,
    no Etherscan key, even the first confirmation of a payment requested the day before.
    """

    async def test_a_transaction_etherscan_still_does_not_show_fails_the_payment(
        self, shop, db, payments, tables, network
    ):
        payment = await a_payment(
            db,
            payments,
            shop.merchant,
            status="processing",
            age=timedelta(days=2),
            waiting=timedelta(hours=24, minutes=1),
            transaction_hash=TX,
        )
        etherscan_answers(network, NOT_SHOWN_YET)

        body = await confirm(shop, payment.id)

        assert body == answer(False, NOT_VERIFIED_IN_TIME, payment, "failed")
        row = await stored(db, payments, payment.id)
        assert (row.status, row.error_message, row.txid) == ("failed", NOT_VERIFIED_IN_TIME, None)
        assert row.get_metadata()["transaction_hash"] == TX
        assert await plans_of(db, tables, shop.merchant) == []

        after = await confirm(shop, payment.id)

        assert after == answer(False, "Cannot confirm payment with status: failed", payment, "failed")
        assert receipt_lookups(network) == 1

    async def test_the_24_hours_count_from_the_first_confirmation_not_from_the_request(
        self, shop, db, payments, tables, network
    ):
        """Requested 25 hours ago, paid just now: Etherscan does not show the transaction yet."""
        payment = await a_payment(db, payments, shop.merchant, age=timedelta(hours=25))
        etherscan_answers(network, NOT_SHOWN_YET, receipt())

        assert await confirm(shop, payment.id) == answer(False, PENDING, payment, "processing")
        row = await stored(db, payments, payment.id)
        assert abs(datetime.now(UTC) - awaiting_since(row)) < timedelta(minutes=5)

        assert (await confirm(shop, payment.id))["payment_status"] == "confirmed"
        assert [plan.tier for plan in await plans_of(db, tables, shop.merchant)] == ["starter"]

    async def test_confirming_again_does_not_restart_the_24_hours(self, shop, db, payments, network):
        payment = await a_payment(
            db,
            payments,
            shop.merchant,
            status="processing",
            age=timedelta(days=3),
            waiting=timedelta(hours=23),
            transaction_hash=TX,
        )
        began = json.loads(payment.metadata_json)["awaiting_since"]
        etherscan_answers(network, NOT_SHOWN_YET)

        assert await confirm(shop, payment.id) == answer(False, PENDING, payment, "processing")
        assert (await stored(db, payments, payment.id)).get_metadata()["awaiting_since"] == began

    @pytest.mark.parametrize(
        "unchecked",
        [RATE_LIMITED, httpx.Response(502, text="Bad Gateway"), httpx.ConnectError("unreachable")],
        ids=["rate-limited", "http-502", "unreachable"],
    )
    async def test_etherscan_failing_after_24_hours_does_not_fail_a_payment_the_old_code_left_waiting(
        self, shop, db, payments, tables, network, caplog, unchecked
    ):
        """
        Until 2026-12-11 every Ethereum payment ended "processing" with its transaction in txid (no
        payment could be verified): one Etherscan hiccup when it is confirmed again must not fail it.
        """
        caplog.set_level(logging.INFO, logger="services.payment.subscription_service")
        payment = await a_payment(db, payments, shop.merchant, status="processing", age=timedelta(days=3), txid=TX)
        network.answer("GET", receipt_url(), unchecked)

        assert await confirm(shop, payment.id) == answer(False, PENDING, payment, "processing")
        row = await stored(db, payments, payment.id)
        assert (row.status, row.error_message, row.get_metadata()["transaction_hash"]) == ("processing", None, TX)
        assert str(payment.id) in logged(caplog)

        etherscan_answers(network, receipt())
        assert (await confirm(shop, payment.id))["success"] is True
        assert [plan.tier for plan in await plans_of(db, tables, shop.merchant)] == ["starter"]

    async def test_no_etherscan_key_after_24_hours_does_not_fail_the_payment(
        self, shop, db, payments, network, monkeypatch
    ):
        services = importlib.import_module("services.payment")
        monkeypatch.setattr(services.ethereum_payment_service, "api_key", "")
        payment = await a_payment(
            db,
            payments,
            shop.merchant,
            status="processing",
            age=timedelta(days=2),
            waiting=timedelta(hours=25),
            transaction_hash=TX,
        )

        assert await confirm(shop, payment.id) == answer(False, PENDING, payment, "processing")
        assert network.sent == []
        assert (await stored(db, payments, payment.id)).status == "processing"

    async def test_no_verifier_after_24_hours_does_not_fail_the_payment(self, shop, db, payments, network, monkeypatch):
        factory = importlib.import_module("services.payment.base").PaymentServiceFactory
        monkeypatch.delitem(factory._services, "ethereum")
        payment = await a_payment(
            db,
            payments,
            shop.merchant,
            status="processing",
            age=timedelta(days=2),
            waiting=timedelta(hours=25),
            transaction_hash=TX,
        )

        assert await confirm(shop, payment.id) == answer(False, PENDING, payment, "processing")
        assert (await stored(db, payments, payment.id)).status == "processing"

    @pytest.mark.parametrize(
        ("updated", "status"),
        [(timedelta(days=3), "failed"), (timedelta(hours=1), "processing")],
        ids=["updated-3-days-ago", "updated-an-hour-ago"],
    )
    async def test_a_payment_the_old_code_left_waiting_counts_from_its_last_update(
        self, shop, db, payments, network, updated, status
    ):
        """It has no "awaiting_since": the old code last updated it when it began to wait."""
        payment = await a_payment(
            db, payments, shop.merchant, status="processing", age=timedelta(days=4), updated=updated, txid=TX
        )
        etherscan_answers(network, NOT_SHOWN_YET)

        assert (await confirm(shop, payment.id))["payment_status"] == status

    async def test_within_24_hours_it_keeps_waiting(self, shop, db, payments, network):
        payment = await a_payment(
            db,
            payments,
            shop.merchant,
            status="processing",
            age=timedelta(days=3),
            waiting=timedelta(hours=23),
            transaction_hash=TX,
        )
        etherscan_answers(network, NOT_SHOWN_YET)

        assert await confirm(shop, payment.id) == answer(False, PENDING, payment, "processing")

    async def test_a_transaction_verified_late_still_activates_the_plan(self, shop, db, payments, tables, network):
        payment = await a_payment(
            db,
            payments,
            shop.merchant,
            status="processing",
            age=timedelta(days=3),
            waiting=timedelta(days=3),
            transaction_hash=TX,
        )
        etherscan_answers(network, receipt())

        body = await confirm(shop, payment.id)

        assert (body["success"], body["payment_status"], body["subscription_tier"]) == (True, "confirmed", "starter")
        assert [plan.tier for plan in await plans_of(db, tables, shop.merchant)] == ["starter"]


# ---------------------------------------------------------------------------
# Transactions that cannot pay the payment
# ---------------------------------------------------------------------------


class TestRefusedTransactions:
    async def test_a_pending_payment_stays_pending(self, shop, db, payments, tables, network):
        payment = await a_payment(db, payments, shop.merchant)
        etherscan_answers(network, receipt(amount=0))

        body = await confirm(shop, payment.id)

        assert body == answer(False, AMOUNT_TOO_LOW, payment, "pending")
        row = await stored(db, payments, payment.id)
        assert (row.status, row.txid, row.error_message) == ("pending", None, None)
        assert "transaction_hash" not in row.get_metadata()
        assert await plans_of(db, tables, shop.merchant) == []

    async def test_a_waiting_payment_whose_transaction_is_refused_fails(self, shop, db, payments, tables, network):
        payment = await a_payment(db, payments, shop.merchant, status="processing", transaction_hash=TX)
        etherscan_answers(network, receipt(to=SOMEONE_ELSE))

        body = await confirm(shop, payment.id)

        assert body == answer(False, WRONG_RECIPIENT, payment, "failed")
        row = await stored(db, payments, payment.id)
        assert (row.status, row.error_message, row.txid) == ("failed", WRONG_RECIPIENT, None)
        assert await plans_of(db, tables, shop.merchant) == []

    @pytest.mark.parametrize("sent", [TX, "0X" + TX[2:].upper()], ids=["same-case", "upper-case"])
    async def test_a_transaction_that_confirmed_another_payment(self, shop, db, payments, tables, network, sent):
        await a_payment(db, payments, shop.other, status="confirmed", txid=TX)
        payment = await a_payment(db, payments, shop.merchant)

        body = await confirm(shop, payment.id, tx=sent)

        assert body == answer(False, ALREADY_USED, payment, "pending")
        assert network.sent == []
        assert (await stored(db, payments, payment.id)).status == "pending"
        assert await plans_of(db, tables, shop.merchant) == []

    async def test_a_transaction_stored_in_capitals_by_another_payment(self, shop, db, payments, tables, network):
        """Before 2026-12-11 a transaction hash was stored as it was sent, capitals included."""
        await a_payment(db, payments, shop.other, status="confirmed", txid="0x" + TX[2:].upper())
        payment = await a_payment(db, payments, shop.merchant)

        body = await confirm(shop, payment.id)

        assert body == answer(False, ALREADY_USED, payment, "pending")
        assert network.sent == []
        assert await plans_of(db, tables, shop.merchant) == []

    async def test_the_transaction_another_merchants_payment_waits_for(
        self, shop, db, payments, tables, network, caplog
    ):
        """
        A transaction hash is public. Until 2026-12-14 a payment kept the transaction it waited for
        only in its metadata: another merchant could confirm their own payment with it once
        Etherscan showed it, and the payer's payment then failed as "already used".
        """
        caplog.set_level(logging.INFO, logger="services.payment.subscription_service")
        theirs = await a_payment(
            db, payments, shop.other, status="processing", waiting=timedelta(minutes=5), transaction_hash=TX
        )
        payment = await a_payment(db, payments, shop.merchant)
        etherscan_answers(network, receipt())

        body = await confirm(shop, payment.id)

        assert body == answer(False, IN_USE, payment, "pending")
        assert receipt_lookups(network) == 0
        assert str(payment.id) in logged(caplog) and str(theirs.id) in logged(caplog)

        # The payer confirms again: their payment gets the plan.
        shop.app.dependency_overrides[importlib.import_module("core.deps").get_current_user] = lambda: shop.other
        payer = await confirm(shop, theirs.id)

        assert (payer["success"], payer["payment_status"], payer["subscription_tier"]) == (True, "confirmed", "starter")
        assert (await stored(db, payments, payment.id)).status == "pending"
        assert await plans_of(db, tables, shop.merchant) == []

    async def test_a_waiting_payment_whose_transaction_another_merchant_used(self, shop, db, payments, network, caplog):
        """It fails, and the error log names both payments, so that support can look into it."""
        caplog.set_level(logging.INFO, logger="services.payment.subscription_service")
        theirs = await a_payment(db, payments, shop.other, status="confirmed", txid=TX)
        payment = await a_payment(
            db, payments, shop.merchant, status="processing", waiting=timedelta(minutes=5), transaction_hash=TX
        )

        body = await confirm(shop, payment.id)

        assert body == answer(False, ALREADY_USED, payment, "failed")
        assert network.sent == []
        errors = logged(caplog)
        assert str(payment.id) in errors and str(theirs.id) in errors

    async def test_two_payments_waiting_for_one_transaction(self, shop, db, payments, tables, network):
        """Both began to wait for it at once (two confirmations at the same moment): the first verified gets it."""
        theirs = await a_payment(
            db, payments, shop.other, status="processing", waiting=timedelta(minutes=5), transaction_hash=TX
        )
        payment = await a_payment(
            db, payments, shop.merchant, status="processing", waiting=timedelta(minutes=5), transaction_hash=TX
        )
        etherscan_answers(network, receipt())

        body = await confirm(shop, payment.id)

        assert (body["success"], body["payment_status"]) == (True, "confirmed")
        shop.app.dependency_overrides[importlib.import_module("core.deps").get_current_user] = lambda: shop.other
        assert await confirm(shop, theirs.id) == answer(False, ALREADY_USED, theirs, "failed")
        assert [plan.tier for plan in await plans_of(db, tables, shop.merchant)] == ["starter"]
        assert await plans_of(db, tables, shop.other) == []

    async def test_a_malformed_hash(self, shop, db, payments, network):
        payment = await a_payment(db, payments, shop.merchant)

        assert await confirm(shop, payment.id, tx="0xabc") == answer(False, HASH_INVALID, payment, "pending")
        assert network.sent == []

    async def test_a_missing_verifier_is_not_the_transactions_fault(self, shop, db, payments, network, monkeypatch):
        """No Ethereum verification service (a server fault): the payment keeps waiting, it does not fail."""
        factory = importlib.import_module("services.payment.base").PaymentServiceFactory
        monkeypatch.delitem(factory._services, "ethereum")
        payment = await a_payment(db, payments, shop.merchant, status="processing", transaction_hash=TX)

        assert await confirm(shop, payment.id) == answer(False, PENDING, payment, "processing")
        assert network.sent == []
        row = await stored(db, payments, payment.id)
        assert (row.status, row.error_message, row.get_metadata()["transaction_hash"]) == ("processing", None, TX)


# ---------------------------------------------------------------------------
# Networks
# ---------------------------------------------------------------------------


class TestNetworks:
    async def test_confirm_without_a_network_uses_the_payments_own(self, shop, db, payments, tables, network):
        payment = await a_payment(db, payments, shop.merchant)
        etherscan_answers(network, receipt())

        response = await shop.client.post(f"/api/v1/payments/{payment.id}/confirm", json={"transaction_hash": TX})

        assert response.status_code == 200, response.text
        assert (response.json()["success"], response.json()["subscription_tier"]) == (True, "starter")

    @pytest.mark.parametrize("sent", ["ethereum", None], ids=["sent-as-ethereum", "no-network-sent"])
    async def test_a_payment_requested_on_bsv_is_refused(self, shop, db, payments, network, sent):
        payment = await a_payment(db, payments, shop.merchant, network="bsv")
        body = {"transaction_hash": TX, **({"network": sent} if sent else {})}

        response = await shop.client.post(f"/api/v1/payments/{payment.id}/confirm", json=body)

        assert response.json() == answer(False, BSV_REFUSAL, payment, "pending")
        assert network.sent == []

    async def test_another_network(self, shop, db, payments, network):
        payment = await a_payment(db, payments, shop.merchant)

        assert await confirm(shop, payment.id, network="polygon") == answer(
            False, NETWORK_NOT_ACCEPTED, payment, "pending"
        )
        assert network.sent == []

    async def test_subscribe_without_a_network_requests_an_ethereum_payment(self, shop, db, payments):
        response = await shop.client.post(SUBSCRIBE, json={"tier": "starter"})

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["network"], body["network_options"], body["recipient_address"], body["amount_raw"]) == (
            "ethereum",
            ["ethereum"],
            SSP_ETH_ADDRESS,
            STARTER_PRICE,
        )
        db.expire_all()
        [row] = (await db.execute(select(payments))).scalars().all()
        assert (str(row.id), row.get_metadata()["network"]) == (body["payment_id"], "ethereum")

    async def test_subscribe_with_bsv_is_still_refused(self, shop, db, payments):
        response = await shop.client.post(SUBSCRIBE, json={"tier": "starter", "network": "bsv"})

        assert (response.status_code, response.json()["detail"]) == (400, BSV_REFUSAL)

    def test_the_schemas_default_to_ethereum(self, shop):
        schemas = importlib.import_module("schemas.payment")

        assert schemas.SubscribeRequest(tier="starter").network == "ethereum"
        request = schemas.PaymentRequest(
            payment_id="p", amount="29.00", amount_raw=1, recipient_address="0x", memo="m", expires_at=datetime.now(UTC)
        )
        assert (request.network, request.network_options) == ("ethereum", ["ethereum"])
        assert schemas.ConfirmPaymentRequest(transaction_hash=TX).network is None

        documented = shop.app.openapi()["components"]["schemas"]
        assert documented["SubscribeRequest"]["properties"]["network"]["default"] == "ethereum"
        assert "default" not in documented["ConfirmPaymentRequest"]["properties"]["network"] or (
            documented["ConfirmPaymentRequest"]["properties"]["network"]["default"] is None
        )


# ---------------------------------------------------------------------------
# The route's 404 and the row lock
# ---------------------------------------------------------------------------


class TestTheRoute:
    async def test_an_unknown_payment_is_404(self, shop, db, payments, network):
        response = await shop.client.post(f"/api/v1/payments/{uuid4()}/confirm", json={"transaction_hash": TX})

        assert (response.status_code, response.json()["detail"]) == (404, "Payment not found")

    async def test_another_merchants_payment_is_404(self, shop, db, payments, network):
        payment = await a_payment(db, payments, shop.other)

        response = await shop.client.post(f"/api/v1/payments/{payment.id}/confirm", json={"transaction_hash": TX})

        assert (response.status_code, response.json()["detail"]) == (404, "Payment not found")
        assert network.sent == []

    async def test_the_payment_row_is_locked_while_it_is_confirmed(self, shop, session_factory):
        """SELECT ... FOR UPDATE: a second confirmation of the payment waits for the first to finish."""
        service_module = importlib.import_module("services.payment.subscription_service")
        statements = []
        async with session_factory() as session:
            real_execute = session.execute

            async def recording_execute(statement, *args, **kwargs):
                statements.append(statement)
                return await real_execute(statement, *args, **kwargs)

            session.execute = recording_execute
            result = await service_module.SubscriptionService(session).confirm_payment(uuid4(), shop.merchant, TX)

        assert result.message == "Payment not found"
        compiled = str(statements[0].compile(dialect=postgresql.dialect()))
        assert compiled.rstrip().endswith("FOR UPDATE"), compiled
