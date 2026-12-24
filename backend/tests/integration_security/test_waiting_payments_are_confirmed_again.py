"""
A payment that waits for its transaction is confirmed again every ten minutes (BUG-549).

Only the merchant's page asked again. Who closed it before the transfer was final had paid and got
no plan, and the payment stayed "processing". The job (workers/tasks/payment_tasks.py), the payment
service and the database (SQLite) are real; Etherscan is replaced, with the fixtures and helpers of
test_r2b_payments_confirm_retry.py.
"""
# ruff: noqa: F811

import importlib
import json
import logging
from datetime import timedelta

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from celery.schedules import crontab

from tests.integration_security.test_r2b_payments_confirm_retry import (  # noqa: F401  fixtures and helpers
    NOT_SHOWN_YET,
    NOT_VERIFIED_IN_TIME,
    OTHER_TX,
    RATE_LIMITED,
    TX,
    a_payment,
    awaiting_since,
    etherscan_answers,
    payments,
    plans_of,
    receipt,
    shop,
    stored,
    subscription_routes,
)

pytestmark = pytest.mark.timeout(300)

MINUTES, HOURS = timedelta(minutes=1), timedelta(hours=1)


@pytest.fixture
def job(shop, session_factory, monkeypatch):
    module = importlib.import_module("workers.tasks.payment_tasks")
    monkeypatch.setattr(module, "get_task_session_maker", lambda: session_factory)
    return module


async def waits(db, payments, owner, *, waiting, updated=None, age=None, tx=TX, **meta):
    """A Starter payment that began to wait for `tx` that long ago, last asked for `updated` ago."""
    return await a_payment(
        db,
        payments,
        owner,
        status="processing",
        age=waiting + MINUTES if age is None else age,
        updated=waiting if updated is None else updated,
        waiting=waiting,
        transaction_hash=tx,
        **meta,
    )


async def test_the_plan_of_a_merchant_who_closed_the_page(job, shop, db, payments, tables, network):
    payment = await waits(db, payments, shop.merchant, waiting=12 * MINUTES)
    etherscan_answers(network, receipt(), mined_at=payment.created_at)

    assert await job._confirm_waiting() == {"confirmed": 1}

    row = await stored(db, payments, payment.id)
    assert (row.status, row.txid) == ("confirmed", TX)
    [plan] = await plans_of(db, tables, shop.merchant)
    assert (plan.tier, plan.status) == ("starter", "active")


async def test_one_that_still_waits_goes_on_waiting(job, shop, db, payments, tables, network):
    payment = await waits(db, payments, shop.merchant, waiting=12 * MINUTES)
    began = awaiting_since(payment)
    etherscan_answers(network, receipt(), mined_at=payment.created_at, confirmations=3)

    assert await job._confirm_waiting() == {"processing": 1}

    row = await stored(db, payments, payment.id)
    assert (row.status, awaiting_since(row)) == ("processing", began)
    assert await plans_of(db, tables, shop.merchant) == []


async def test_a_transaction_nobody_knows_after_a_day_ends_the_wait(job, shop, db, payments, network):
    payment = await waits(db, payments, shop.merchant, waiting=25 * HOURS, updated=7 * HOURS)
    etherscan_answers(network, NOT_SHOWN_YET)

    assert await job._confirm_waiting() == {"failed": 1}

    row = await stored(db, payments, payment.id)
    assert (row.status, row.error_message) == ("failed", NOT_VERIFIED_IN_TIME)


@pytest.mark.parametrize(
    ("waiting", "last_try", "asked"),
    [
        (23 * HOURS, 1 * MINUTES, True),
        (25 * HOURS, 5 * HOURS, False),
        (25 * HOURS, 7 * HOURS, True),
    ],
)
async def test_how_often_it_is_asked_for(job, shop, db, payments, network, waiting, last_try, asked):
    """Past a day only an outage keeps it waiting, and each try logs an error: four a day, not 144."""
    await waits(db, payments, shop.merchant, waiting=waiting, updated=last_try)
    etherscan_answers(network, RATE_LIMITED)

    assert await job._confirm_waiting() == ({"processing": 1} if asked else {})


async def test_payments_with_nothing_to_ask_for_are_left_alone(job, shop, db, payments, network):
    others = [
        await a_payment(db, payments, shop.merchant),
        await a_payment(db, payments, shop.merchant, status="failed", transaction_hash=TX),
        await a_payment(db, payments, shop.merchant, status="processing"),
        await a_payment(db, payments, shop.merchant, status="processing", network="bsv", transaction_hash=TX),
    ]

    assert await job._confirm_waiting() == {}  # and Etherscan was not asked: the network fixture refuses

    for payment in others:
        row = await stored(db, payments, payment.id)
        assert (row.status, json.loads(row.metadata_json)) == (payment.status, json.loads(payment.metadata_json))


async def test_the_transaction_an_old_payment_kept_in_its_txid_column(job, shop, db, payments, network):
    payment = await a_payment(db, payments, shop.merchant, status="processing", age=2 * HOURS, txid=TX)
    etherscan_answers(network, receipt(), mined_at=payment.created_at)

    assert await job._confirm_waiting() == {"confirmed": 1}


async def test_one_that_raises_does_not_stop_the_others(job, shop, db, payments, network, monkeypatch, caplog):
    first = await waits(db, payments, shop.merchant, waiting=5 * MINUTES)
    broken = await waits(db, payments, shop.other, waiting=2 * MINUTES, tx=OTHER_TX)
    etherscan_answers(network, receipt(), mined_at=first.created_at)
    confirm = job.SubscriptionService.confirm_payment

    async def raises_for_the_broken_one(self, payment_id, user, transaction_hash, network=None):
        if payment_id == broken.id:
            raise RuntimeError("a row with its values")
        return await confirm(self, payment_id, user, transaction_hash, network)

    monkeypatch.setattr(job.SubscriptionService, "confirm_payment", raises_for_the_broken_one)
    with caplog.at_level(logging.INFO, logger=job.__name__):
        assert await job._confirm_waiting() == {"error": 1, "confirmed": 1}

    assert f"Payment {broken.id} could not be confirmed again: RuntimeError" in caplog.text
    assert "a row with its values" not in caplog.text


async def test_the_one_asked_for_longest_ago_comes_first(job, shop, db, payments, monkeypatch):
    """A slow run stops before its end. With the newest first, the same ones were left out each time."""
    old = await waits(db, payments, shop.merchant, waiting=2 * HOURS, updated=30 * MINUTES)
    new = await waits(db, payments, shop.other, waiting=5 * MINUTES, updated=2 * MINUTES, tx=OTHER_TX)
    asked = []

    async def recorded(self, payment_id, user, transaction_hash, network=None):
        asked.append(payment_id)
        raise RuntimeError

    monkeypatch.setattr(job.SubscriptionService, "confirm_payment", recorded)
    await job._confirm_waiting()

    assert asked == [old.id, new.id]


async def test_the_end_of_the_job_is_no_failure_of_a_payment(job, shop, db, payments, monkeypatch):
    await waits(db, payments, shop.merchant, waiting=5 * MINUTES)

    async def stopped(*args, **kwargs):
        raise SoftTimeLimitExceeded()

    monkeypatch.setattr(job.SubscriptionService, "confirm_payment", stopped)
    with pytest.raises(SoftTimeLimitExceeded):
        await job._confirm_waiting()


async def test_a_slow_run_leaves_the_rest_for_the_next(job, shop, db, payments, network, monkeypatch, caplog):
    payment = await waits(db, payments, shop.merchant, waiting=5 * MINUTES)
    monkeypatch.setattr(job, "STOP_ASKING_AFTER_SECONDS", -1)

    with caplog.at_level(logging.WARNING, logger=job.__name__):
        assert await job._confirm_waiting() == {}

    assert "1 of 1 left for the next run" in caplog.text
    assert (await stored(db, payments, payment.id)).status == "processing"


def test_the_worker_runs_it_every_ten_minutes(job):
    app = importlib.import_module("workers.celery_app").celery_app
    entry = app.conf.beat_schedule["confirm-waiting-payments"]

    assert (entry["task"], entry["schedule"]) == (job.confirm_waiting_payments.name, crontab(minute="*/10"))
    assert "workers.tasks.payment_tasks" in app.conf.include
