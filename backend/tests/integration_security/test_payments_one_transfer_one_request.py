"""
A transfer of MNEE pays one payment request: the one it was made for (BUG-554).

Until 2026-12-23 every request for a plan asked for the same amount, and any transfer of at least
that much to SSP's address confirmed any of them. A transaction hash is public: another merchant
could confirm their own request with the payer's, or send it before Etherscan showed it and so keep
it from the payer for as long as their payment waited. Now:
  * a request asks for an amount of its own: the plan's price plus a reference of 1 to 999 price
    units (10**-5 MNEE) that no other request of the last 24 hours has;
  * a transfer pays a request when it sends exactly that amount, in a block made in the 24 hours
    after the request, and has 12 confirmations;
  * a payment that waits for a transaction does not keep it from the others.

The real routes and services on SQLite, with the fixtures and helpers of
test_r2b_payments_confirm_retry.py; only Etherscan is replaced. SQLite has no advisory locks:
TestTwoRequestsAtOnce gives its sessions Postgres' (AdvisoryLocks).
"""
# ruff: noqa: F811

import asyncio
import importlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func
from sqlalchemy.dialects import postgresql
from sqlmodel import select

from tests.integration_security.test_product_sync_bulk_relink import AdvisoryLocks
from tests.integration_security.test_r2b_payments_confirm_retry import (  # noqa: F401  fixtures and helpers
    ALREADY_USED,
    BLOCK_URL,
    HEIGHT_URL,
    NOT_FINAL_YET,
    PAYER,
    PENDING,
    RATE_LIMITED,
    SOMEONE_ELSE,
    STARTER_PRICE,
    SUBSCRIBE,
    TX,
    a_payment,
    answer,
    confirm,
    etherscan_answers,
    payments,
    plans_of,
    receipt,
    shop,
    stored,
    subscription_routes,
)

DAY = timedelta(hours=24)  # how long a transfer may follow its request
CLOCKS = timedelta(minutes=5)  # how far Ethereum's clock and ours may differ
SECOND = timedelta(seconds=1)

STARTER_AMOUNTS = range(STARTER_PRICE + 1, STARTER_PRICE + 1000)  # what a Starter request can ask for
OWN = STARTER_PRICE + 37  # the amount of one request: 29.00037 MNEE
ASKED_AS = "29.00037"

WRONG_AMOUNT = (
    "This payment asks for exactly {} MNEE, and the transaction sends another amount. "
    "If you sent MNEE for it, contact support with the transaction hash."
)
NOT_IN_TIME = (
    "This payment can only be paid in the 24 hours after its request, and the transaction was made at another time. "
    "If you sent MNEE for it, contact support with the transaction hash."
)
NO_AMOUNT_FREE = "No payment request can be made for this plan right now. Please try again later."


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def sign_in(shop, user) -> None:
    shop.app.dependency_overrides[importlib.import_module("core.deps").get_current_user] = lambda: user


async def subscribe(shop, **body):
    return await shop.client.post(SUBSCRIBE, json={"tier": "starter", **body})


async def requested(shop, db, payments, user):
    """The payment stored for a Starter request of `user` (who stays signed in)."""
    sign_in(shop, user)
    response = await subscribe(shop)
    assert response.status_code == 200, response.text
    payment = await stored(db, payments, UUID(response.json()["payment_id"]))
    db.expunge(payment)
    return payment


async def earlier_requests(db, payments, owner, amounts, *, statuses=("confirmed",), age=timedelta(hours=2)):
    """Starter requests that `owner` made `age` ago, one for each of `amounts`."""
    made = datetime.now(UTC) - age
    db.add_all(
        payments(
            id=uuid4(),
            user_id=owner.id,
            amount="29",
            amount_raw=amount_raw,
            status=statuses[position % len(statuses)],
            created_at=made,
            updated_at=made,
            metadata_json=json.dumps({"tier": "starter", "billing_cycle": "monthly", "network": "ethereum"}),
        )
        for position, amount_raw in enumerate(amounts)
    )
    await db.commit()


async def number_of(db, payments) -> int:
    return (await db.execute(select(func.count()).select_from(payments))).scalar_one()


def transfer(amount_raw: int) -> dict:
    """The receipt of a transfer of `amount_raw` price units to SSP (the token counts in 10**-18 MNEE)."""
    return receipt(amount_raw * 10**13)


# ---------------------------------------------------------------------------
# The amount of a request
# ---------------------------------------------------------------------------


class TestARequestAsksForAnAmountOfItsOwn:
    @pytest.mark.parametrize(
        ("tier", "billing_cycle", "price"),
        [("starter", "monthly", 29), ("professional", "yearly", 990), ("enterprise", "yearly", 2990)],
    )
    async def test_the_price_and_a_reference_in_the_answer_and_in_the_row(
        self, shop, db, payments, tier, billing_cycle, price
    ):
        response = await shop.client.post(SUBSCRIBE, json={"tier": tier, "billing_cycle": billing_cycle})

        assert response.status_code == 200, response.text
        asked = response.json()
        reference = asked["amount_raw"] - price * 100_000
        assert 1 <= reference <= 999
        assert asked["amount"] == f"{price}.{reference:05d}"
        row = await stored(db, payments, UUID(asked["payment_id"]))
        assert (row.amount_raw, row.amount) == (asked["amount_raw"], asked["amount"])
        [listed] = (await shop.client.get("/api/v1/payments/history")).json()["payments"]
        assert listed["amount"] == asked["amount"]

    async def test_a_request_handed_out_again_keeps_its_amount(self, shop, db, payments):
        first, second = [(await subscribe(shop)).json() for _ in range(2)]

        assert await number_of(db, payments) == 1
        asked = ("payment_id", "amount", "amount_raw", "recipient_address", "memo", "network")
        assert [second[field] for field in asked] == [first[field] for field in asked]

    async def test_a_request_from_before_is_handed_out_again_with_the_amount_it_asked_for(self, shop, db, payments):
        """Its merchant may have paid that amount already: the plan's price, without a reference."""
        old = await a_payment(db, payments, shop.merchant, age=timedelta(minutes=30))

        asked = (await subscribe(shop)).json()

        assert (asked["payment_id"], asked["amount_raw"], asked["amount"]) == (str(old.id), STARTER_PRICE, "29.00000")

    async def test_an_amount_of_the_last_24_hours_is_not_given_again(self, shop, db, payments):
        """Whoever made those requests and whatever became of them: the one amount left is given."""
        left = STARTER_PRICE + 512
        given = [amount for amount in STARTER_AMOUNTS if amount != left]
        statuses = ("pending", "processing", "confirmed", "failed")
        await earlier_requests(db, payments, shop.merchant, given[:8], statuses=statuses)
        await earlier_requests(db, payments, shop.other, given[8:], statuses=statuses)

        assert (await subscribe(shop)).json()["amount_raw"] == left

    async def test_the_reference_is_drawn_by_secrets_from_the_free_ones(self, shop, db, payments, monkeypatch):
        await earlier_requests(db, payments, shop.other, STARTER_AMOUNTS[:3])
        drawn_from = []

        def draw(amounts):
            drawn_from.append(list(amounts))
            return amounts[100]

        monkeypatch.setattr("secrets.choice", draw)

        asked = (await subscribe(shop)).json()

        assert drawn_from == [list(STARTER_AMOUNTS[3:])]
        assert asked["amount_raw"] == STARTER_AMOUNTS[103]

    @pytest.mark.parametrize(
        ("age", "free"),
        [(DAY + timedelta(minutes=4), False), (DAY + timedelta(minutes=6), True)],
        ids=["24-hours-4-minutes", "24-hours-6-minutes"],
    )
    async def test_when_an_amount_is_free_again(self, shop, db, payments, age, free):
        """
        A transfer may follow its request by 24 hours and come 5 minutes before it on Ethereum's
        clock. Two requests of one amount are further apart than both together: no transfer pays
        the one or the other.
        """
        oldest, *others = STARTER_AMOUNTS
        await earlier_requests(db, payments, shop.other, [oldest], age=age)
        await earlier_requests(db, payments, shop.other, others)

        response = await subscribe(shop)

        if free:
            assert response.json()["amount_raw"] == oldest
        else:
            assert (response.status_code, response.json()["detail"]) == (503, NO_AMOUNT_FREE)

    async def test_no_amount_left(self, shop, db, payments):
        """Refused, and nothing is stored. The other plans have amounts of their own."""
        await earlier_requests(db, payments, shop.other, STARTER_AMOUNTS)

        response = await subscribe(shop)

        assert (response.status_code, response.json()["detail"]) == (503, NO_AMOUNT_FREE)
        assert await number_of(db, payments) == 999
        assert (await subscribe(shop, tier="professional")).status_code == 200

    async def test_one_merchant_cannot_take_all_amounts_of_a_plan(self, shop, db, payments):
        """Each new text in billing_cycle makes another request, and nothing else limits their number."""
        answers = [await subscribe(shop, billing_cycle=f"monthly {number}") for number in range(21)]

        assert [response.status_code for response in answers] == [200] * 20 + [503]
        assert answers[-1].json()["detail"] == NO_AMOUNT_FREE
        assert await number_of(db, payments) == 20
        sign_in(shop, shop.other)
        assert (await subscribe(shop)).status_code == 200


class TestTwoRequestsAtOnce:
    """The amount is chosen, and the request of a moment ago looked for, by one request at a time."""

    @pytest.fixture
    def at_once(self, shop, session_factory, monkeypatch):
        """at_once.run(user, user) -> what each asks for; the draw is the lowest free amount, not a random one."""
        monkeypatch.setattr("secrets.choice", min)
        locks = AdvisoryLocks()
        service_class = importlib.import_module("services.payment.subscription_service").SubscriptionService

        async def request(name, user):
            async with session_factory() as session:
                locks.watch(session, name)
                asked, _payment = await service_class(session).create_subscription_payment(user=user, tier="starter")
                return asked

        async def run(*users):
            requests = [request(f"request {number}", user) for number, user in enumerate(users)]
            return await asyncio.wait_for(asyncio.gather(*requests), timeout=60)

        return SimpleNamespace(run=run, locks=locks)

    async def test_two_merchants_get_two_amounts(self, shop, at_once):
        first, second = await at_once.run(shop.merchant, shop.other)

        assert len(at_once.locks.waited) == 1, "the two requests did not run at the same time"
        assert {first.amount_raw, second.amount_raw} == set(STARTER_AMOUNTS[:2])

    async def test_a_double_click_makes_one_request(self, shop, db, payments, at_once):
        first, second = await at_once.run(shop.merchant, shop.merchant)

        assert len(at_once.locks.waited) == 1, "the two requests did not run at the same time"
        assert (first.payment_id, first.amount_raw) == (second.payment_id, second.amount_raw)
        assert await number_of(db, payments) == 1


# ---------------------------------------------------------------------------
# The transfer that pays a request
# ---------------------------------------------------------------------------


class TestATransferPaysTheRequestItWasMadeFor:
    async def test_the_payers_transfer_does_not_pay_another_merchants_request(
        self, shop, db, payments, tables, network
    ):
        """BUG-554: both ask for Starter, one pays, and the other sends the payer's hash first."""
        payers = await requested(shop, db, payments, shop.other)
        others = await requested(shop, db, payments, shop.merchant)
        etherscan_answers(network, transfer(payers.amount_raw))

        body = await confirm(shop, others.id)

        assert body == answer(False, WRONG_AMOUNT.format(others.amount), others, "pending")
        assert await plans_of(db, tables, shop.merchant) == []

        sign_in(shop, shop.other)
        assert (await confirm(shop, payers.id))["payment_status"] == "confirmed"
        assert [plan.tier for plan in await plans_of(db, tables, shop.other)] == ["starter"]

    @pytest.mark.parametrize(
        "sent",
        [OWN * 10**13 - 1, OWN * 10**13 + 1, STARTER_PRICE * 10**13, (OWN + 1) * 10**13, 99 * 10**18, 0],
        ids=["a-token-unit-less", "a-token-unit-more", "the-plans-price", "another-reference", "a-dearer-plan", "none"],
    )
    async def test_another_amount_is_refused(self, shop, db, payments, tables, network, sent):
        payment = await a_payment(db, payments, shop.merchant, amount_raw=OWN)
        etherscan_answers(network, receipt(sent))

        body = await confirm(shop, payment.id)

        assert body == answer(False, WRONG_AMOUNT.format(ASKED_AS), payment, "pending")
        row = await stored(db, payments, payment.id)
        assert (row.status, row.txid, "transaction_hash" in row.get_metadata()) == ("pending", None, False)
        assert await plans_of(db, tables, shop.merchant) == []

    @pytest.mark.parametrize(
        ("after_the_request", "pays"),
        [(-CLOCKS - SECOND, False), (-CLOCKS + SECOND, True), (DAY, True), (DAY + SECOND, False)],
        ids=["before-it", "just-before-it", "after-24-hours", "later"],
    )
    async def test_the_block_is_made_in_the_24_hours_after_the_request(
        self, shop, db, payments, tables, network, after_the_request, pays
    ):
        """When the merchant confirms does not matter: here a week after the request."""
        payment = await a_payment(db, payments, shop.merchant, amount_raw=OWN, age=timedelta(days=7))
        etherscan_answers(network, transfer(OWN), mined_at=payment.created_at + after_the_request)

        body = await confirm(shop, payment.id)

        if pays:
            assert body["payment_status"] == "confirmed"
            assert [plan.tier for plan in await plans_of(db, tables, shop.merchant)] == ["starter"]
        else:
            assert body == answer(False, NOT_IN_TIME, payment, "pending")
            assert await plans_of(db, tables, shop.merchant) == []

    async def test_a_late_transfer_is_refused_without_waiting_for_its_confirmations(self, shop, db, payments, network):
        payment = await a_payment(db, payments, shop.merchant, amount_raw=OWN, age=timedelta(days=2))
        etherscan_answers(network, transfer(OWN), confirmations=1)

        assert await confirm(shop, payment.id) == answer(False, NOT_IN_TIME, payment, "pending")

    async def test_a_waiting_payment_whose_transfer_came_too_late_fails(self, shop, db, payments, network):
        payment = await a_payment(
            db,
            payments,
            shop.merchant,
            amount_raw=OWN,
            status="processing",
            age=timedelta(days=2),
            waiting=timedelta(hours=1),
            transaction_hash=TX,
        )
        etherscan_answers(network, transfer(OWN))

        assert await confirm(shop, payment.id) == answer(False, NOT_IN_TIME, payment, "failed")
        assert (await stored(db, payments, payment.id)).error_message == NOT_IN_TIME

    @pytest.mark.parametrize(
        "unreadable",
        [
            httpx.Response(502, text="Bad Gateway"),
            httpx.ConnectError("unreachable"),
            httpx.Response(200, json=RATE_LIMITED),
            httpx.Response(200, json={"result": None}),
            httpx.Response(200, json={"result": {"timestamp": "soon"}}),
            httpx.Response(200, json={"result": {"timestamp": "0x" + "f" * 30}}),
        ],
        ids=["http-502", "unreachable", "rate-limited", "no-block", "not-a-number", "no-such-time"],
    )
    async def test_a_block_time_that_cannot_be_read_is_not_a_refusal(
        self, shop, db, payments, tables, network, unreadable
    ):
        payment = await a_payment(db, payments, shop.merchant, amount_raw=OWN)
        etherscan_answers(network, transfer(OWN))
        network.answer("GET", BLOCK_URL, unreadable)

        assert await confirm(shop, payment.id) == answer(False, PENDING, payment, "processing")
        assert await plans_of(db, tables, shop.merchant) == []

        etherscan_answers(network, transfer(OWN))
        assert (await confirm(shop, payment.id))["payment_status"] == "confirmed"

    async def test_a_receipt_without_its_block_is_not_a_refusal(self, shop, db, payments, network):
        payment = await a_payment(db, payments, shop.merchant, amount_raw=OWN)
        without_block = transfer(OWN)
        without_block["result"]["blockNumber"] = None
        etherscan_answers(network, without_block)

        assert await confirm(shop, payment.id) == answer(False, PENDING, payment, "processing")


class TestATransferNeedsTwelveConfirmations:
    async def test_eleven_are_not_enough(self, shop, db, payments, tables, network):
        payment = await a_payment(db, payments, shop.merchant, amount_raw=OWN)
        etherscan_answers(network, transfer(OWN), confirmations=11)

        assert await confirm(shop, payment.id) == answer(False, NOT_FINAL_YET, payment, "processing")
        assert await plans_of(db, tables, shop.merchant) == []

        etherscan_answers(network, transfer(OWN), confirmations=12)
        assert (await confirm(shop, payment.id))["payment_status"] == "confirmed"
        assert [plan.tier for plan in await plans_of(db, tables, shop.merchant)] == ["starter"]

    @pytest.mark.parametrize(
        "unreadable",
        [
            httpx.Response(502, text="Bad Gateway"),
            httpx.ConnectError("unreachable"),
            httpx.Response(200, json=RATE_LIMITED),
        ],
        ids=["http-502", "unreachable", "rate-limited"],
    )
    async def test_a_number_that_cannot_be_read(self, shop, db, payments, tables, network, unreadable):
        payment = await a_payment(db, payments, shop.merchant, amount_raw=OWN)
        etherscan_answers(network, transfer(OWN))
        network.answer("GET", HEIGHT_URL, unreadable)

        assert await confirm(shop, payment.id) == answer(False, NOT_FINAL_YET, payment, "processing")
        assert await plans_of(db, tables, shop.merchant) == []


# ---------------------------------------------------------------------------
# A transaction and more than one payment
# ---------------------------------------------------------------------------


class TestAWaitingPaymentKeepsNoTransaction:
    async def test_the_payer_is_confirmed_while_another_merchants_payment_waits_for_the_hash(
        self, shop, db, payments, tables, network
    ):
        """The other merchant sent the hash before Etherscan showed it. The payer could not confirm then."""
        others = await a_payment(
            db,
            payments,
            shop.other,
            amount_raw=OWN + 1,
            status="processing",
            waiting=timedelta(minutes=5),
            transaction_hash=TX,
        )
        payment = await a_payment(db, payments, shop.merchant, amount_raw=OWN)
        etherscan_answers(network, transfer(OWN))

        assert (await confirm(shop, payment.id))["payment_status"] == "confirmed"
        assert [plan.tier for plan in await plans_of(db, tables, shop.merchant)] == ["starter"]

        sign_in(shop, shop.other)
        assert await confirm(shop, others.id) == answer(False, ALREADY_USED, others, "failed")
        assert await plans_of(db, tables, shop.other) == []

    async def test_an_old_payment_with_the_transaction_in_its_txid_column(self, shop, db, payments, network):
        """
        Before 2026-12-11 a waiting payment held its transaction in the unique column, so no other
        payment can store it there: refused, not a database error (BUG-553's audit empties the column).
        """
        await a_payment(db, payments, shop.other, status="processing", age=timedelta(days=30), txid=TX)
        payment = await a_payment(db, payments, shop.merchant, amount_raw=OWN)
        etherscan_answers(network, transfer(OWN))

        assert await confirm(shop, payment.id) == answer(False, ALREADY_USED, payment, "pending")


class TestAnotherPlanIsRunning:
    """The job confirms a waiting payment by itself, perhaps after the merchant paid for another plan."""

    @staticmethod
    async def runs(db, tables, merchant, tier, *, began, days=30):
        now = datetime.now(UTC)
        db.add(
            tables.Subscription(
                user_id=merchant.id,
                tier=tier,
                current_period_start=now - began,
                current_period_end=now + timedelta(days),
            )
        )
        await db.commit()

    @pytest.mark.parametrize(
        ("running", "days"), [("professional", 30), ("starter", 365)], ids=["a-higher-plan", "a-year-of-the-same"]
    )
    async def test_an_older_request_does_not_take_it_away(self, shop, db, payments, tables, network, running, days):
        payment = await a_payment(db, payments, shop.merchant, amount_raw=OWN, age=timedelta(hours=2))
        await self.runs(db, tables, shop.merchant, running, began=timedelta(hours=1), days=days)
        etherscan_answers(network, transfer(OWN), mined_at=payment.created_at)

        body = await confirm(shop, payment.id)

        assert (body["payment_status"], body["subscription_tier"]) == ("confirmed", running)
        assert body["message"] == f"Payment confirmed! Your {running.title()} subscription is now active."
        [plan] = await plans_of(db, tables, shop.merchant)
        assert plan.tier == running
        assert plan.current_period_end - datetime.now(UTC) > timedelta(days=days - 1)

    @pytest.mark.parametrize(
        ("running", "began", "days"),
        [("professional", timedelta(days=3), 30), ("professional", timedelta(0), -1), ("free", timedelta(0), 30)],
        ids=["requested-later", "its-time-is-over", "the-free-plan"],
    )
    async def test_else_the_plan_paid_for_replaces_it(self, shop, db, payments, tables, network, running, began, days):
        payment = await a_payment(db, payments, shop.merchant, amount_raw=OWN, age=timedelta(hours=2))
        await self.runs(db, tables, shop.merchant, running, began=began, days=days)
        etherscan_answers(network, transfer(OWN), mined_at=payment.created_at)

        assert (await confirm(shop, payment.id))["subscription_tier"] == "starter"
        assert [plan.tier for plan in await plans_of(db, tables, shop.merchant)] == ["starter"]

    async def test_the_plans_of_a_merchant_are_activated_one_after_the_other(
        self, shop, db, payments, network, session_factory
    ):
        """Two payments confirmed at the same moment made two subscriptions: a database error for one."""
        payment = await a_payment(db, payments, shop.merchant, amount_raw=OWN)
        etherscan_answers(network, transfer(OWN))
        service_class = importlib.import_module("services.payment.subscription_service").SubscriptionService
        sent = []
        async with session_factory() as session:
            execute = session.execute

            async def recorded(statement, *args, **kwargs):
                sent.append(" ".join(str(statement.compile(dialect=postgresql.dialect())).split()))
                return await execute(statement, *args, **kwargs)

            session.execute = recorded
            assert (await service_class(session).confirm_payment(payment.id, shop.merchant, TX)).success

        [lock] = [number for number, sql in enumerate(sent) if sql.endswith("FOR NO KEY UPDATE")]
        assert "FROM users" in sent[lock]
        assert "FROM subscriptions" in sent[lock + 1]


# ---------------------------------------------------------------------------
# How often a client may ask
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "body", "refusal"),
    [("subscribe", {"tier": "free"}, 400), (f"{uuid4()}/confirm", {"transaction_hash": TX}, 404)],
    ids=["subscribe", "confirm"],
)
async def test_a_client_may_ask_thirty_times_a_minute(shop, path, body, refusal):
    """A confirmation asks Etherscan, whose quota the payments of all merchants share."""
    answers = [await shop.client.post(f"/api/v1/payments/{path}", json=body) for _ in range(31)]
    assert [answer.status_code for answer in answers] == [refusal] * 30 + [429]


# ---------------------------------------------------------------------------
# What the subscription says of the merchant's products
# ---------------------------------------------------------------------------


async def test_the_products_used_are_the_merchants(shop, db, tables):
    """products_used was always 0. No route enforces product_limit; the dashboard counts the same products."""
    active = [True, False, True]
    db.add_all(tables.Product(user_id=shop.merchant.id, name="Mug", is_active=value) for value in active)
    db.add(tables.Product(user_id=shop.other.id, name="Another merchant's"))
    await db.commit()

    used = [(await shop.client.get("/api/v1/payments/subscription")).json()]  # no subscription yet
    used += [(await shop.client.post("/api/v1/payments/downgrade-to-free")).json() for _ in range(2)]
    used += [(await shop.client.get("/api/v1/payments/subscription")).json()]

    assert [(answer["products_used"], answer["product_limit"]) for answer in used] == [(3, 5)] * 4


# ---------------------------------------------------------------------------
# Requests from before 2026-12-23
# ---------------------------------------------------------------------------


class TestARequestFromBeforeAsksForThePlansPrice:
    """BUG-553's audit confirms the payments left "processing" since before 2026-12-11 this way."""

    async def test_its_transfer_confirms_it(self, shop, db, payments, tables, network):
        payment = await a_payment(db, payments, shop.merchant, status="processing", age=timedelta(days=30), txid=TX)
        etherscan_answers(network, transfer(STARTER_PRICE), mined_at=payment.created_at + timedelta(minutes=10))

        assert (await confirm(shop, payment.id))["payment_status"] == "confirmed"
        assert [plan.tier for plan in await plans_of(db, tables, shop.merchant)] == ["starter"]

    async def test_a_transfer_older_than_the_request_does_not(self, shop, db, payments, tables, network):
        payment = await a_payment(db, payments, shop.merchant, status="processing", age=timedelta(days=30), txid=TX)
        etherscan_answers(network, transfer(STARTER_PRICE), mined_at=payment.created_at - timedelta(days=1))

        assert await confirm(shop, payment.id) == answer(False, NOT_IN_TIME, payment, "failed")
        assert await plans_of(db, tables, shop.merchant) == []


# ---------------------------------------------------------------------------
# What the requests may say
# ---------------------------------------------------------------------------


class TestTheRequests:
    async def test_a_client_that_still_sends_its_address_is_not_refused(self, shop, db, payments, network):
        """The address was never read, and the amount needs none: the payer is the transfer's sender."""
        payment = await a_payment(db, payments, shop.merchant, amount_raw=OWN)
        etherscan_answers(network, transfer(OWN))

        body = await confirm(shop, payment.id, from_address=SOMEONE_ELSE)

        assert body["payment_status"] == "confirmed"
        assert (await stored(db, payments, payment.id)).from_address == PAYER
        documented = shop.app.openapi()["components"]["schemas"]["ConfirmPaymentRequest"]["properties"]
        assert set(documented) == {"transaction_hash", "network"}

    async def test_the_refusal_of_a_network_does_not_offer_bsv(self, shop, db):
        service = importlib.import_module("services.payment.subscription_service").SubscriptionService(db)

        with pytest.raises(ValueError, match="Invalid network: polygon") as refused:
            await service.create_subscription_payment(user=shop.merchant, tier="starter", network="polygon")

        assert "ethereum" in str(refused.value)
        assert "bsv" not in str(refused.value).lower()
