# ruff: noqa: F811
"""
The hourly run: one background job per merchant (2026-12-29).

  BUG-1004  One job generated the recommendations of every merchant, always in the same order, until
            Celery's time limit ended it: the products after that were never looked at, and no
            automatic apply came after them. Now the hourly job only queues a job for each merchant
            (generate_recommendations_for_merchant), which works for a minute or so and queues itself
            for the rest.
  BUG-931   A pending recommendation of a merchant without an active pricing rule was not looked at
            again when a setting let it through later. Those merchants get a job too.

The real tasks, services and models on SQLite, the real core.config and the real Redis client, which
asks a small Redis in this process; Celery's queue and its worker are a stand-in (tests/hourly_run.py).
The time that passes while a product is looked at is the test's (Clock). No price is read from a
store, and the push to one is a stand-in. The merchant's own run is in
tests/test_generate_all_in_the_background.py.
"""

import asyncio
import importlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from kombu.transport.redis import Channel

from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_settings import PricingSettings
from models.product import Product
from models.user import User
from tests.hourly_run import SECRET, Job, a_worker, open_transactions, run_hourly
from tests.test_r3b_gen_a_pricing_routes import (  # noqa: F401  fixtures and helpers
    AUTOMATIC,
    _mock_core_config,
    _mock_core_logging,
    a_competitor,
    a_merchant,
    a_product,
    a_rule,
    a_store_link,
    app,
    no_store_reads,
    save,
    session_factory,
    store,
    stored,
)

pytestmark = pytest.mark.timeout(300)

PENDING, APPLIED, EXPIRED = (
    RecommendationStatus.PENDING,
    RecommendationStatus.APPLIED,
    RecommendationStatus.EXPIRED,
)


# ---------------------------------------------------------------------------
# This file's fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def tasks(app):
    """The real task module, on the application modules of `app`."""
    return importlib.import_module("workers.tasks.pricing_tasks")


@pytest_asyncio.fixture
async def worker(tasks, session_factory, monkeypatch):
    monkeypatch.setattr(tasks, "get_task_session_maker", lambda: session_factory)
    async with a_worker(tasks) as worker:
        yield worker


class Clock:
    """
    The time for the tasks: `now` moves only when the test lets time pass, and time.monotonic with it.
    """

    def __init__(self, now: datetime):
        self.now = now

    def passes(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(tasks, monkeypatch) -> Clock:
    """In the middle of an hour, a minute after the last hourly run began."""
    clock = Clock(datetime.now(UTC).replace(minute=1, second=0, microsecond=0))

    class TheClocksTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now.astimezone(tz)

    monkeypatch.setattr(tasks, "datetime", TheClocksTime)
    monkeypatch.setattr(tasks, "monotonic", lambda: clock.now.timestamp())
    return clock


@pytest.fixture
def looked_at(app, clock, monkeypatch) -> list[UUID]:
    """The products a recommendation is generated for, in order; each takes 25 of the clock's seconds."""
    seen = []
    generate = app.RecommendationService.generate_recommendation

    async def generate_recommendation(self, product, *args, **kwargs):
        seen.append(product.id)
        clock.passes(25)
        return await generate(self, product, *args, **kwargs)

    monkeypatch.setattr(app.RecommendationService, "generate_recommendation", generate_recommendation)
    return seen


async def a_shop(session_factory, products: int = 1, **settings) -> SimpleNamespace:
    """A merchant with a rule that raises the price of each of their products, 40.00, by 5 %."""
    user_id = await a_merchant(session_factory, **settings)
    await a_rule(session_factory, user_id, applies_to_all_products=True)
    return SimpleNamespace(
        user_id=user_id,
        products=[await a_product(session_factory, user_id, f"Product {n}") for n in range(products)],
    )


async def a_pending_one(session_factory, user_id: UUID, product_id: UUID | None = None, **fields) -> UUID:
    """A pending recommendation, 40.00 -> 39.20, for a product opted in to automatic pricing, in a store."""
    if product_id is None:
        product_id = await a_product(session_factory, user_id, "Waiting", auto_pricing_enabled=True)
        await a_store_link(session_factory, user_id, product_id)
    now = datetime.now(UTC)
    recommendation = PriceRecommendation(
        **{
            "id": uuid4(),
            "user_id": user_id,
            "product_id": product_id,
            "current_price": Decimal("40.00"),
            "recommended_price": Decimal("39.20"),
            "change_percent": Decimal("-2.00"),
            "confidence_score": Decimal("0.90"),
            "reasoning": "Undercut the competitor",
            "factors": {},
            "status": PENDING,
            "requires_approval": False,
            "valid_until": now + timedelta(days=2),
            "created_at": now,
            **fields,
        }
    )
    await save(session_factory, recommendation)
    return recommendation.id


async def change(session_factory, model, id_: UUID, **fields) -> None:
    async with session_factory() as db:
        row = await db.get(model, id_)
        for name, value in fields.items():
            setattr(row, name, value)
        await db.commit()


async def recommended(session_factory) -> list[UUID]:
    """The products that have a recommendation, once for each."""
    return sorted(rec.product_id for rec in await stored(session_factory, PriceRecommendation))


async def status_of(session_factory, recommendation_id: UUID) -> RecommendationStatus:
    async with session_factory() as db:
        return (await db.get(PriceRecommendation, recommendation_id)).status


async def is_at_work(tasks, user_id: UUID) -> bool:
    return await tasks.generation_runs.is_taken(tasks.generation_runs.AT_WORK, user_id)


# ---------------------------------------------------------------------------
# The hourly job chooses merchants and queues their jobs
# ---------------------------------------------------------------------------


async def test_every_merchant_there_is_work_for_gets_a_job(tasks, worker, session_factory):
    """An active rule is work, and so is a pending recommendation once automatic approval is on (BUG-931)."""
    with_a_rule = (await a_shop(session_factory)).user_id
    waiting = await a_merchant(session_factory, **AUTOMATIC)
    await a_pending_one(session_factory, waiting)

    closed = (await a_shop(session_factory)).user_id
    await change(session_factory, User, closed, is_active=False)
    closed_and_waiting = await a_merchant(session_factory, **AUTOMATIC)
    await a_pending_one(session_factory, closed_and_waiting)
    await change(session_factory, User, closed_and_waiting, is_active=False)
    rule_switched_off = await a_merchant(session_factory)
    await a_rule(session_factory, rule_switched_off, applies_to_all_products=True, is_active=False)
    approves_by_hand = await a_merchant(session_factory)
    await a_pending_one(session_factory, approves_by_hand)
    nothing_waits = await a_merchant(session_factory, **AUTOMATIC)
    await a_pending_one(session_factory, nothing_waits, status=APPLIED)
    too_late = await a_merchant(session_factory, **AUTOMATIC)
    expired = await a_pending_one(session_factory, too_late)
    await change(session_factory, PriceRecommendation, expired, valid_until=datetime.now(UTC) - timedelta(minutes=1))

    result = await tasks._generate_all_recommendations()

    assert sorted(job.args for job in worker.waiting) == sorted([str(user)] for user in (with_a_rule, waiting))
    assert result == {"merchants_queued": 2, "recommendations_expired": 1, "errors": 0}
    assert await status_of(session_factory, expired) == EXPIRED


async def test_without_a_merchant_the_old_recommendations_expire_all_the_same(tasks, worker, session_factory):
    user_id = await a_merchant(session_factory)
    old = await a_pending_one(session_factory, user_id)
    await change(session_factory, PriceRecommendation, old, valid_until=datetime.now(UTC) - timedelta(minutes=1))

    result = await tasks._generate_all_recommendations()

    assert (result, worker.waiting) == ({"merchants_queued": 0, "recommendations_expired": 1, "errors": 0}, [])


@pytest.mark.parametrize(
    ("begins", "ends"),
    [("10:00:00", "10:58"), ("10:20:00", "10:58"), ("09:59:58", "10:58"), ("10:56:59", "10:58"), ("10:57:00", "11:58")],
)
async def test_a_job_that_waits_is_dropped_before_the_next_hourly_run(
    tasks, worker, clock, session_factory, begins, ends
):
    """Also when the clocks differ a little, or the run comes late. A run of the last minutes is the next hour's."""
    await a_shop(session_factory)
    clock.now = datetime.fromisoformat(f"2026-12-29T{begins}+00:00")

    await tasks._generate_all_recommendations()

    (job,) = worker.waiting
    assert job.kwargs["until"] == f"2026-12-29T{ends}:00+00:00"
    left = datetime.fromisoformat(job.kwargs["until"]) - clock.now
    assert job.options["expires"] == min(left.total_seconds(), 3600)
    assert job.options["ignore_result"] is True


async def test_the_hourly_jobs_wait_behind_every_other_job(tasks, worker, session_factory):
    """A store's sync or a merchant's own run does not wait until every merchant's hourly job is done:
    kombu asks Redis for the lists of its priority steps in their order, and a job without one is in the first."""
    await a_shop(session_factory)

    await tasks._generate_all_recommendations()

    (job,) = worker.waiting
    assert Channel.priority_steps.index(job.options["priority"]) > Channel.priority_steps.index(0)


async def test_celery_itself_takes_the_jobs(tasks, worker, session_factory, monkeypatch):
    """The other tests have a stand-in for apply_async. Here it is Celery's own, up to the message it sends."""
    task, sent = tasks.generate_recommendations_for_merchant, []
    monkeypatch.setattr(task, "apply_async", partial(task.__class__.apply_async, task))
    monkeypatch.setattr(
        tasks.celery_app.amqp,
        "send_task_message",
        lambda producer, name, message, **options: sent.append((name, message, options)),
    )
    user_id = (await a_shop(session_factory)).user_id

    await tasks._generate_all_recommendations()
    await tasks.generation_runs.start_own_run(user_id, "the merchant's run")

    for name, message, options in sent:
        assert (name, message.body[0], options["queue"].name) == (task.name, [str(user_id)], "celery")
        assert message.headers["ignore_result"] is True
        expires_in = datetime.fromisoformat(message.headers["expires"]) - datetime.now(UTC)
        assert timedelta() < expires_in <= timedelta(hours=1)
    assert [message.body[1]["run_id"] for _, message, _ in sent] == [None, "the merchant's run"]
    assert [options.get("priority") for _, _, options in sent] == [6, None]


async def test_no_merchant_is_always_last(tasks, worker, clock, session_factory):
    """A slow worker drops the jobs at the end of the hour: they are other merchants' the next time."""
    merchants = {str((await a_shop(session_factory)).user_id) for _ in range(6)}
    first_half = []

    for _hour in range(4):
        await tasks._generate_all_recommendations()
        queued = [job.args[0] for job in worker.waiting]
        assert set(queued) == merchants and len(queued) == 6
        first_half.append(set(queued[:3]))
        worker.waiting.clear()
        clock.passes(3600)

    assert set().union(*first_half) == merchants
    assert set.intersection(*first_half) == set()


@pytest.mark.parametrize("step", ["_MERCHANTS_STEP", "_OWN_LISTS_STEP"])
@pytest.mark.parametrize("hours_need", [3, 10])
def test_a_long_list_is_done_after_little_more_than_the_hours_it_needs(tasks, hours_need, step):
    """One place further each hour would do as well for six merchants. Of a thousand it would leave
    the last ones out for weeks, when an hour is long enough for a third or a tenth of them."""
    ids = [uuid4() for _ in range(1000)]
    begun = datetime(2026, 12, 29, 10, 58, tzinfo=UTC)
    for start in range(100):
        done = set()
        for hour in range(start, start + 2 * hours_need):
            until = begun + timedelta(hours=hour)
            done.update(tasks._rotated(ids, until, getattr(tasks, step))[: 1000 // hours_need])
        assert done == set(ids), start


def test_a_merchant_with_a_turn_every_few_hours_gets_to_all_products(tasks, monkeypatch):
    """The worker gets to a third of the merchants in an hour, and to a fifth of a merchant's products.
    Were both lists moved on by the same step, half of the products would never be looked at."""
    merchants, products = ([uuid4() for _ in range(30)] for _ in range(2))
    done = {merchant: set() for merchant in merchants}
    for hour in range(75):
        until = datetime(2026, 12, 29, 10, 58, tzinfo=UTC) + timedelta(hours=hour)
        for merchant in tasks._rotated(merchants, until, tasks._MERCHANTS_STEP)[:10]:
            done[merchant].update(tasks._Place().still_to_do(products, until)[:6])

    assert all(seen == set(products) for seen in done.values())


@pytest.fixture
def when_queued(tasks, worker, monkeypatch):
    """when_queued(do) -> do() is called for every job that is given to the queue, before it takes it."""

    def set_up(do):
        monkeypatch.setattr(
            tasks.generate_recommendations_for_merchant,
            "apply_async",
            lambda *args, **kwargs: do() or worker.put(*args, **kwargs),
        )

    return set_up


async def test_a_queue_that_does_not_answer_is_asked_once(tasks, worker, session_factory, when_queued):
    for _ in range(3):
        await a_shop(session_factory)
    worker.takes_jobs = False
    asked = []
    when_queued(lambda: asked.append(1))

    result = await tasks._generate_all_recommendations()

    assert result == {"merchants_queued": 0, "recommendations_expired": 0, "errors": 1}
    assert len(asked) == 1


async def test_no_transaction_is_open_while_the_queue_answers(tasks, session_factory, when_queued):
    await a_shop(session_factory)
    seen = []
    with open_transactions() as begun:
        when_queued(lambda: seen.append(len(begun)))
        await tasks._generate_all_recommendations()

    assert seen == [0]


async def test_celerys_time_limit_can_end_a_long_queueing(tasks, worker, session_factory, when_queued):
    """It cancels the job, which only takes effect where the job waits for something."""
    for _ in range(3):
        await a_shop(session_factory)
    run = asyncio.create_task(tasks._generate_all_recommendations())
    when_queued(lambda: run.cancel() and None)

    with pytest.raises(asyncio.CancelledError):
        await run

    assert len(worker.waiting) == 1


# ---------------------------------------------------------------------------
# A merchant's run
# ---------------------------------------------------------------------------


async def test_every_product_is_looked_at_once_over_several_jobs(tasks, worker, looked_at, session_factory):
    """Each product takes 25 s and a job has 60: it begins three, and the next job goes on after them."""
    shop = await a_shop(session_factory, products=8)

    await tasks._generate_all_recommendations()
    results = await worker.do_all()

    assert [result["products_checked"] for result in results] == [3, 3, 2]
    assert sorted(looked_at) == sorted(shop.products)
    assert await recommended(session_factory) == sorted(shop.products)


async def test_only_the_products_an_active_rule_applies_to_are_looked_at(tasks, worker, looked_at, session_factory):
    """Not one that has a competitor's price alone: the merchant's own Generate looks at that too."""
    user_id = await a_merchant(session_factory)
    await a_rule(session_factory, user_id, applies_to_categories=["Skin"])
    covered = await a_product(session_factory, user_id, "Serum", category="Skin")
    await a_product(session_factory, user_id, "Old serum", category="Skin", is_active=False)
    await a_competitor(session_factory, user_id, await a_product(session_factory, user_id, "Lamp"))

    await run_hourly(tasks)

    assert looked_at == [covered]


async def test_the_next_job_expires_with_the_run_and_waits_behind_the_others_too(
    tasks, worker, clock, looked_at, session_factory
):
    shop = await a_shop(session_factory, products=4)
    await tasks._generate_all_recommendations()
    (first,) = worker.waiting

    await worker.do_next()

    (following,) = worker.waiting
    assert following.args == [str(shop.user_id)]
    assert following.kwargs["until"] == first.kwargs["until"]
    assert clock.now + timedelta(seconds=following.options["expires"]) == datetime.fromisoformat(first.kwargs["until"])
    assert (following.options["priority"], following.options["ignore_result"]) == (first.options["priority"], True)


async def test_a_run_ends_when_the_next_hourly_run_is_due(tasks, worker, clock, looked_at, session_factory):
    await a_shop(session_factory, products=8)
    await tasks._generate_all_recommendations()
    clock.now = clock.now.replace(minute=57, second=20)

    results = await worker.do_all()

    assert [result["products_checked"] for result in results] == [2]
    assert clock.now.minute == 58
    assert await recommended(session_factory) == sorted(looked_at)


async def test_a_catalogue_too_long_for_an_hour_begins_elsewhere_in_the_next(
    tasks, worker, clock, looked_at, session_factory
):
    shop = await a_shop(session_factory, products=6)
    seen_in = []

    for _hour in range(4):
        await tasks._generate_all_recommendations()
        clock.now = clock.now.replace(minute=57, second=0)  # time for three products
        await worker.do_all()
        seen_in.append(list(looked_at))
        looked_at.clear()
        clock.now = clock.now.replace(minute=0) + timedelta(hours=1)

    assert [len(seen) for seen in seen_in] == [3, 3, 3, 3]
    assert {product for seen in seen_in for product in seen} == set(shop.products)


async def test_a_product_added_or_deleted_during_the_run_moves_no_other(tasks, worker, looked_at, session_factory):
    """Every job reads the products anew, and goes on by their ids."""
    shop = await a_shop(session_factory, products=8)
    await tasks._generate_all_recommendations()
    await worker.do_next()
    left = set(shop.products) - set(looked_at)
    gone = left.pop()
    await change(session_factory, Product, gone, is_active=False)
    await change(session_factory, Product, looked_at[-1], is_active=False)  # the one the next job goes on after

    await worker.do_all()

    assert len(looked_at) == len(set(looked_at)) == 7
    assert set(looked_at) == set(shop.products) - {gone}


async def test_the_pending_ones_come_first_and_once(app, tasks, worker, clock, session_factory, monkeypatch):
    """BUG-1004: the automatic applies came after every product of every merchant, so a run that Celery
    ended had none."""
    shop = await a_shop(session_factory, products=4, **AUTOMATIC)
    waiting = await a_pending_one(session_factory, shop.user_id)
    steps = []
    approve = tasks.ApprovalService.process_auto_approvals
    generate = app.RecommendationService.generate_recommendation

    async def process_auto_approvals(self, *args, **kwargs):
        steps.append("pending")
        return await approve(self, *args, **kwargs)

    async def generate_recommendation(self, *args, **kwargs):
        steps.append(await status_of(session_factory, waiting))
        clock.passes(25)
        return await generate(self, *args, **kwargs)

    monkeypatch.setattr(tasks.ApprovalService, "process_auto_approvals", process_auto_approvals)
    monkeypatch.setattr(app.RecommendationService, "generate_recommendation", generate_recommendation)

    await tasks._generate_all_recommendations()
    results = await worker.do_all()

    assert steps == ["pending", APPLIED, APPLIED, APPLIED, APPLIED, APPLIED]
    assert [(result["auto_applied"], result["products_checked"]) for result in results] == [(1, 3), (0, 2)]


@pytest.fixture
def slow_checks(tasks, clock, monkeypatch) -> None:
    """The automatic checks of one pending recommendation take 35 of the clock's seconds: a job has time for two."""
    may_apply = tasks.ApprovalService._may_apply_automatically

    async def may_apply_automatically(self, *args):
        clock.passes(35)
        return await may_apply(self, *args)

    monkeypatch.setattr(tasks.ApprovalService, "_may_apply_automatically", may_apply_automatically)


async def test_the_pending_ones_stop_when_the_time_is_up_and_the_products_get_theirs(
    tasks, worker, clock, looked_at, slow_checks, session_factory
):
    """The others wait for the next hourly run."""
    shop = await a_shop(session_factory, products=1, **AUTOMATIC)
    pending = [await a_pending_one(session_factory, shop.user_id) for _ in range(4)]

    async def applied() -> int:
        return [await status_of(session_factory, rec) for rec in pending].count(APPLIED)

    await tasks._generate_all_recommendations()
    await worker.do_next()
    assert (await applied(), looked_at) == (2, [])
    await worker.do_all()
    assert (await applied(), set(shop.products) <= set(looked_at)) == (2, True)

    for _hour in range(3):
        clock.now = clock.now.replace(minute=0) + timedelta(hours=1)
        await tasks._generate_all_recommendations()
        await worker.do_all()

    assert await applied() == 4


async def test_old_ones_that_are_refused_every_hour_do_not_keep_a_new_one_waiting(
    tasks, worker, clock, looked_at, slow_checks, session_factory
):
    """BUG-1004 again, in the list of one merchant: a job has time for two of these five."""
    user_id = await a_merchant(session_factory, **AUTOMATIC)
    now = datetime.now(UTC)
    for age in range(2, 6):
        by_hand = await a_product(session_factory, user_id, f"By hand {age}")  # not opted in
        await a_pending_one(session_factory, user_id, by_hand, created_at=now - timedelta(hours=age))
    new = await a_pending_one(session_factory, user_id, created_at=now - timedelta(hours=1))

    for _hour in range(5):
        await tasks._generate_all_recommendations()
        await worker.do_all()
        clock.now = clock.now.replace(minute=0) + timedelta(hours=1)

    assert await status_of(session_factory, new) == APPLIED


@pytest.mark.parametrize(("begin_at", "ages"), [(0, {4, 3}), (0.5, {2, 1}), (0.99, {1, 4})])
async def test_the_pending_ones_go_by_their_age_from_the_given_place_on(tasks, session_factory, begin_at, ages):
    """The oldest first, for whoever names no place, and round to it."""
    user_id = await a_merchant(session_factory, **AUTOMATIC)
    now = datetime.now(UTC)
    age_of = {
        await a_pending_one(session_factory, user_id, created_at=now - timedelta(hours=age)): age
        for age in (1, 4, 2, 3)  # not in the order they are stored
    }
    time_for = iter([True, True, False])
    place = {"begin_at": begin_at} if begin_at else {}

    async with session_factory() as db:
        applied = await tasks.ApprovalService(db).process_auto_approvals(
            user_id, keep_going=lambda: next(time_for), **place
        )

    assert {age_of[recommendation.id] for recommendation in applied} == ages


async def test_a_pending_one_of_a_merchant_without_a_rule_is_looked_at_again(tasks, worker, looked_at, session_factory):
    """BUG-931: the merchant had switched automatic approval off, and the last rule too."""
    user_id = await a_merchant(session_factory, **{**AUTOMATIC, "auto_approve_enabled": False})
    waiting = await a_pending_one(session_factory, user_id)
    await a_rule(session_factory, user_id, applies_to_all_products=True, is_active=False)
    await tasks._generate_all_recommendations()
    await worker.do_all()
    assert await status_of(session_factory, waiting) == PENDING

    (settings,) = await stored(session_factory, PricingSettings)
    await change(session_factory, PricingSettings, settings.id, auto_approve_enabled=True)
    result = await run_hourly(tasks)

    assert await status_of(session_factory, waiting) == APPLIED
    assert (result["auto_applied"], result["products_checked"], looked_at) == (1, 0, [])
    (product,) = await stored(session_factory, Product)
    assert product.current_price == Decimal("39.20")


async def test_an_account_closed_since_its_job_was_queued_gets_nothing(tasks, worker, looked_at, session_factory):
    shop = await a_shop(session_factory, products=2, **AUTOMATIC)
    waiting = await a_pending_one(session_factory, shop.user_id)
    await tasks._generate_all_recommendations()
    await change(session_factory, User, shop.user_id, is_active=False)

    (result,) = await worker.do_all()

    assert result == {"products_checked": 0, "recommendations_created": 0, "auto_applied": 0, "errors": 0}
    assert (await status_of(session_factory, waiting), looked_at) == (PENDING, [])


@pytest.mark.parametrize("switched_off", ["the account", "the products"])
async def test_what_is_switched_off_during_a_job_gets_nothing_more(
    app, tasks, worker, session_factory, monkeypatch, switched_off
):
    shop = await a_shop(session_factory, products=3)
    rows = [(User, shop.user_id)] if switched_off == "the account" else [(Product, id_) for id_ in shop.products]
    generate = app.RecommendationService.generate_recommendation

    async def generate_recommendation(self, *args, **kwargs):
        recommendation = await generate(self, *args, **kwargs)
        for model, id_ in rows:
            await change(session_factory, model, id_, is_active=False)
        return recommendation

    monkeypatch.setattr(app.RecommendationService, "generate_recommendation", generate_recommendation)

    result = await run_hourly(tasks)

    assert (result["recommendations_created"], result["errors"]) == (1, 0)
    assert len(await recommended(session_factory)) == 1


# ---------------------------------------------------------------------------
# What fails
# ---------------------------------------------------------------------------


@pytest.fixture
def fails_at(app, looked_at, monkeypatch):
    """fails_at(place, error): the generation for the product that comes at this place raises."""

    def set_up(place: int, error: BaseException):
        generate = app.RecommendationService.generate_recommendation

        async def generate_recommendation(self, *args, **kwargs):
            recommendation = await generate(self, *args, **kwargs)
            if len(looked_at) == place:
                raise error
            return recommendation

        monkeypatch.setattr(app.RecommendationService, "generate_recommendation", generate_recommendation)

    return set_up


async def test_a_product_that_fails_does_not_end_the_run(tasks, worker, looked_at, fails_at, session_factory):
    shop = await a_shop(session_factory, products=5)
    fails_at(2, RuntimeError(SECRET))

    result = await run_hourly(tasks)

    assert sorted(looked_at) == sorted(shop.products)
    assert (result["products_checked"], result["recommendations_created"], result["errors"]) == (5, 4, 1)


@pytest.mark.parametrize(("step", "done"), [("the pending ones", 3), ("a product", 2)])
async def test_a_write_that_is_refused_does_not_end_the_run(
    app, tasks, worker, session_factory, monkeypatch, step, done
):
    """After it the session refuses every call, until it is rolled back."""
    shop = await a_shop(session_factory, products=3)
    service, method = {
        "the pending ones": (tasks.ApprovalService, "process_auto_approvals"),
        "a product": (app.RecommendationService, "generate_recommendation"),
    }[step]
    works = getattr(service, method)
    refused = []

    async def refused_once(self, *args, **kwargs):
        if not refused:
            refused.append(step)
            self.db.add(User(id=shop.user_id, email="taken@example.com", username="taken", hashed_password="x"))
            await self.db.flush()
        return await works(self, *args, **kwargs)

    monkeypatch.setattr(service, method, refused_once)

    await run_hourly(tasks)

    assert (refused, len(await recommended(session_factory))) == ([step], done)


async def test_a_job_that_celery_ends_leaves_the_merchant_free_and_the_rest_to_the_next(
    tasks, worker, looked_at, fails_at, session_factory
):
    """At its soft time limit the job is cancelled (workers/event_loop.py). The product it was at is
    not tried again in this run: one that always takes too long would else keep all the others waiting."""
    shop = await a_shop(session_factory, products=4)
    fails_at(2, asyncio.CancelledError())
    await tasks._generate_all_recommendations()

    with pytest.raises(asyncio.CancelledError):
        await worker.do_next()
    assert not await is_at_work(tasks, shop.user_id)
    await worker.do_all()

    assert sorted(looked_at) == sorted(shop.products)


async def test_a_worker_that_dies_does_not_leave_the_merchant_locked(app, tasks, worker, looked_at, session_factory):
    """Its mark ends by itself, once Celery would have killed the job for its time."""
    shop = await a_shop(session_factory)
    runs = tasks.generation_runs
    settings = importlib.import_module("core.config").settings
    assert await runs.take(runs.AT_WORK, shop.user_id, "the dead worker's job", settings.CELERY_TASK_TIME_LIMIT + 30)
    await tasks._generate_all_recommendations()
    (job,) = worker.waiting

    assert "skipped" in await worker.do(job)
    assert looked_at == []

    worker.redis.passed += settings.CELERY_TASK_TIME_LIMIT + 30
    assert (await worker.do(job))["products_checked"] == 1


async def test_a_job_delivered_again_after_its_worker_died_goes_on_at_once(tasks, worker, looked_at, session_factory):
    shop = await a_shop(session_factory)
    await tasks._generate_all_recommendations()
    (job,) = worker.waiting
    runs = tasks.generation_runs
    await runs.take(runs.AT_WORK, shop.user_id, job.id, runs.AT_WORK_SECONDS)  # and then its worker was gone

    assert (await worker.do(job))["products_checked"] == 1


async def test_a_job_that_comes_no_further_queues_no_other(tasks, worker, session_factory, monkeypatch):
    """Else a database that is down would be asked again and again until the hour is over."""
    shop = await a_shop(session_factory)
    await tasks._generate_all_recommendations()

    async def no_database(*args, **kwargs):
        raise ConnectionRefusedError(SECRET)

    monkeypatch.setattr(tasks.generation_runs, "products_covered", no_database)
    with pytest.raises(ConnectionRefusedError):
        await worker.do_next()  # the pending ones were looked at: the next job begins with the products
    with pytest.raises(ConnectionRefusedError):
        await worker.do_next()

    assert worker.waiting == []
    assert not await is_at_work(tasks, shop.user_id)


# ---------------------------------------------------------------------------
# One job at a time for a merchant, and none waits for another merchant's
# ---------------------------------------------------------------------------


@pytest.fixture
def store_of(app, monkeypatch):
    """store_of(user_id) -> .asked is set once this merchant's store is asked, which answers when .answers is."""
    stores: dict[UUID, SimpleNamespace] = {}
    generate = app.RecommendationService.generate_recommendation

    async def generate_recommendation(self, product, user_id, *args, **kwargs):
        if slow := stores.get(user_id):
            slow.asked.set()
            await slow.answers.wait()
        return await generate(self, product, user_id, *args, **kwargs)

    monkeypatch.setattr(app.RecommendationService, "generate_recommendation", generate_recommendation)

    def slow_store(user_id: UUID) -> SimpleNamespace:
        stores[user_id] = SimpleNamespace(asked=asyncio.Event(), answers=asyncio.Event())
        return stores[user_id]

    return slow_store


async def test_two_merchants_do_not_wait_for_each_other(tasks, worker, store_of, session_factory):
    slow, quick = await a_shop(session_factory), await a_shop(session_factory)
    slow_store = store_of(slow.user_id)
    await tasks._generate_all_recommendations()
    jobs = {job.args[0]: job for job in worker.waiting}
    running = asyncio.create_task(worker.do(jobs[str(slow.user_id)]))
    await slow_store.asked.wait()

    result = await worker.do(jobs[str(quick.user_id)])

    assert (result["products_checked"], running.done()) == (1, False)
    assert await recommended(session_factory) == quick.products
    slow_store.answers.set()
    assert (await running)["products_checked"] == 1


async def test_two_jobs_for_one_merchant_do_not_run_side_by_side(tasks, worker, store_of, session_factory):
    """Two hourly runs: the second job ends without a word, and touches neither the products nor the first's mark."""
    shop = await a_shop(session_factory)
    slow_store = store_of(shop.user_id)
    await tasks._generate_all_recommendations()
    await tasks._generate_all_recommendations()
    first, second = worker.waiting
    running = asyncio.create_task(worker.do(first))
    await slow_store.asked.wait()

    assert "skipped" in await worker.do(second)

    assert await is_at_work(tasks, shop.user_id)
    slow_store.answers.set()
    assert (await running)["recommendations_created"] == 1
    assert not await is_at_work(tasks, shop.user_id)


async def test_without_redis_an_hourly_job_does_nothing(tasks, worker, looked_at, session_factory, monkeypatch):
    """Nobody knows then whether another job is at work for the merchant."""
    shop = await a_shop(session_factory)
    lines = []
    monkeypatch.setattr(tasks.generation_runs.logger, "warning", lambda text, *args: lines.append(text % args))
    monkeypatch.setattr(tasks.generation_runs.settings, "REDIS_URL", "redis://:s3cret@127.0.0.1:1/0")

    result = await worker.do(Job("job", [str(shop.user_id)], {}, {}))

    assert ("skipped" in result, looked_at, worker.waiting) == (True, [], [])
    assert lines == ["The marks of the recommendation runs could not be asked for: ConnectionError"]


# ---------------------------------------------------------------------------
# The marks
# ---------------------------------------------------------------------------


async def test_a_mark_is_its_holders_until_it_is_given_back_or_ends(tasks, worker):
    runs, user_id = tasks.generation_runs, uuid4()

    assert not await runs.is_taken(runs.AT_WORK, user_id)
    assert await runs.take(runs.AT_WORK, user_id, "one", 100)
    assert await runs.is_taken(runs.AT_WORK, user_id)
    assert not await runs.take(runs.AT_WORK, user_id, "another", 500)
    assert await runs.take(runs.AT_WORK, uuid4(), "another", 100)  # another merchant's
    assert await runs.take(runs.ASKED, user_id, "another", 100)  # the merchant's other mark
    assert worker.redis.marks()[f"at-work:{user_id}"] == ("one", 100)

    worker.redis.passed += 60
    assert await runs.take(runs.AT_WORK, user_id, "one", 100)  # renewed
    assert worker.redis.marks()[f"at-work:{user_id}"] == ("one", 100)

    await runs.give_back(runs.AT_WORK, user_id, "another")
    assert await runs.is_taken(runs.AT_WORK, user_id)
    await runs.give_back(runs.AT_WORK, user_id, "one")
    assert await runs.take(runs.AT_WORK, user_id, "another", 100)

    worker.redis.passed += 100
    assert await runs.take(runs.AT_WORK, user_id, "one", 100)


async def test_a_mark_that_another_took_meanwhile_stays(tasks, worker, monkeypatch):
    """It ended just after its holder had asked whether it still has it."""
    runs, user_id = tasks.generation_runs, uuid4()
    await runs.take(runs.AT_WORK, user_id, "one", 100)
    read = worker.redis._answer

    def answer(command, *args):
        answered = read(command, *args)
        if command == "GET":
            worker.redis.stored[args[0]] = ("another", 1000)
        return answered

    monkeypatch.setattr(worker.redis, "_answer", answer)
    await runs.give_back(runs.AT_WORK, user_id, "one")

    assert worker.redis.marks()[f"at-work:{user_id}"] == ("another", 1000)


async def test_a_redis_that_does_not_answer_is_given_up_soon(tasks, worker, monkeypatch):
    """A request of the merchant waits for it, and one of the worker's few processes."""

    async def silence(reader, writer):
        await reader.read()
        writer.close()

    runs = tasks.generation_runs
    async with await asyncio.start_server(silence, "127.0.0.1", 0) as server:
        address = f"redis://127.0.0.1:{server.sockets[0].getsockname()[1]}/0"
        monkeypatch.setattr(runs.settings, "REDIS_URL", address)
        monkeypatch.setattr(runs, "_STEP_LIMIT", 60)  # the client tries a step again: all of it has a limit too
        async with asyncio.timeout(20):
            with pytest.raises(runs.MarksUnavailableError):
                await runs.take(runs.AT_WORK, uuid4(), "one", 100)


def test_a_job_ends_long_before_celery_ends_it_and_its_mark_after(app, tasks):
    settings = importlib.import_module("core.config").settings
    assert 60 < tasks.MERCHANT_RUN_SECONDS < settings.CELERY_TASK_SOFT_TIME_LIMIT / 2
    assert tasks.generation_runs.AT_WORK_SECONDS > settings.CELERY_TASK_TIME_LIMIT
