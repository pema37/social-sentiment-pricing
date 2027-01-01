# ruff: noqa: F811
"""
BUG-1041 (2026-12-29): the merchant's own Generate for a long catalogue runs in the background.

POST /pricing/recommendations/generate-all went through the whole catalogue before it answered. More
than 25 products are queued now, as a run the merchant asked for: the task
generate_recommendations_for_merchant (workers/tasks/pricing_tasks.py) works on them, job after job.

The real routes, tasks, services and models on SQLite. The queue, its worker, Redis and the time that
passes are those of tests/test_hourly_run_per_merchant.py.
"""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from models.price_history import ChangeReason, PriceHistory
from tests.hourly_run import SECRET, open_transactions
from tests.test_hourly_run_per_merchant import (  # noqa: F401  fixtures and helpers
    PENDING,
    a_pending_one,
    a_shop,
    clock,
    looked_at,
    recommended,
    status_of,
    store_of,
    tasks,
    worker,
)
from tests.test_r3b_gen_a_pricing_routes import (  # noqa: F401  fixtures and helpers
    AUTOMATIC,
    _mock_core_config,
    _mock_core_logging,
    a_competitor,
    a_merchant,
    a_product,
    a_rule,
    api,
    app,
    generate_all,
    no_store_reads,
    save,
    session_factory,
    store,
)

pytestmark = pytest.mark.timeout(300)

NOT_STARTED = {"detail": "The recommendations could not be started. Try again in a few minutes."}


def queued(products: int) -> dict:
    """The answer for a run in the background: the counts of any other, and two fields more."""
    return {
        "message": f"Products worked on in the background: {products}. New recommendations appear on the pricing page.",
        "products_checked": 0,
        "recommendations_created": 0,
        "recommendations_applied": 0,
        "recommendations_by_source": {"rule_based": 0, "competitor_only": 0},
        "results": [],
        "queued": True,
        "products_queued": products,
    }


@pytest.fixture
def a_signed_in_shop(app, api, session_factory, monkeypatch):
    """a_signed_in_shop(n) -> a merchant with n products under one rule, who makes the requests. More than
    3 are a long catalogue here."""
    monkeypatch.setattr(app.generation_routes, "_IN_THE_REQUEST", 3)

    async def set_up(products: int, **settings):
        shop = await a_shop(session_factory, products=products, **settings)
        api.user_id = shop.user_id
        return shop

    return set_up


async def post_generate_all(api) -> tuple[int, dict]:
    response = await api.client.post("/api/v1/pricing/recommendations/generate-all")
    return response.status_code, response.json()


# ---------------------------------------------------------------------------
# What the request does itself, and what it queues
# ---------------------------------------------------------------------------


async def test_25_products_are_worked_on_while_the_merchant_waits(api, worker, looked_at, session_factory):
    shop = await a_shop(session_factory, products=25)
    api.user_id = shop.user_id

    body = await generate_all(api)

    assert (body["products_checked"], body["recommendations_created"]) == (25, 25)
    assert [result["product_id"] for result in body["results"]] == [str(id_) for id_ in shop.products]
    assert "queued" not in body
    assert await recommended(session_factory) == sorted(looked_at) == sorted(shop.products)
    assert (worker.waiting, worker.redis.marks()) == ([], {})


async def test_26_products_are_queued_and_done_in_the_background(api, worker, looked_at, session_factory):
    """The same products as in the request: also one that has a competitor's price and no rule."""
    api.user_id = await a_merchant(session_factory)
    await a_rule(session_factory, api.user_id, applies_to_categories=["Skin"])
    products = [await a_product(session_factory, api.user_id, f"Serum {n}", category="Skin") for n in range(25)]
    products.append(await a_product(session_factory, api.user_id, "Lamp"))
    await a_competitor(session_factory, api.user_id, products[-1])
    await a_product(session_factory, api.user_id, "Chair")  # neither
    await a_product(session_factory, api.user_id, "Old serum", category="Skin", is_active=False)

    assert await post_generate_all(api) == (200, queued(26))

    assert looked_at == []
    (job,) = worker.waiting
    assert job.args == [str(api.user_id)]
    assert job.options == {"expires": 3600, "ignore_result": True}

    await worker.do_all()

    assert sorted(looked_at) == sorted(products)
    assert set(await recommended(session_factory)) >= set(products[:-1])
    assert worker.redis.marks() == {}


async def test_the_background_run_is_the_merchants_own(tasks, api, worker, a_signed_in_shop, session_factory):
    """Their cooldown holds back the scheduled runs only, as in the request. And it leaves alone what else
    is pending: the hourly run may apply that, and the merchant asked for recommendations."""
    shop = await a_signed_in_shop(5, **AUTOMATIC, global_cooldown_hours=24)
    waiting = await a_pending_one(session_factory, shop.user_id)
    an_hour_ago = datetime.now(UTC) - timedelta(hours=1)
    changed = PriceHistory(
        product_id=shop.products[0],
        user_id=shop.user_id,
        old_price=Decimal("38.00"),
        new_price=Decimal("40.00"),
        change_percent=Decimal("5.26"),
        change_reason=ChangeReason.RECOMMENDATION_APPLIED,
        created_at=an_hour_ago,
    )
    await save(session_factory, changed)

    await generate_all(api)
    await worker.do_all()

    assert set(await recommended(session_factory)) >= set(shop.products)
    assert await status_of(session_factory, waiting) == PENDING


@pytest.mark.parametrize(("products", "marks_taken"), [(5, 1), (2, 2)])
async def test_no_transaction_is_open_while_redis_answers(
    app, api, worker, a_signed_in_shop, monkeypatch, products, marks_taken
):
    await a_signed_in_shop(products)
    seen = []
    runs = app.generation_routes.generation_runs
    take = runs.take

    async def take_and_note(*args):
        seen.append(len(begun))
        return await take(*args)

    monkeypatch.setattr(runs, "take", take_and_note)
    with open_transactions() as begun:
        await generate_all(api)

    assert seen == [0] * marks_taken


async def test_the_api_answers_others_while_the_queue_is_slow(tasks, api, worker, a_signed_in_shop, monkeypatch):
    await a_signed_in_shop(5)
    others_were_answered = threading.Event()

    def apply_async(*args, **kwargs):
        assert others_were_answered.wait(10), "the API stood still"
        worker.put(*args, **kwargs)

    monkeypatch.setattr(tasks.generate_recommendations_for_merchant, "apply_async", apply_async)
    request = asyncio.create_task(post_generate_all(api))
    await asyncio.sleep(0.2)
    others_were_answered.set()

    assert await request == (200, queued(5))


# ---------------------------------------------------------------------------
# One run at a time
# ---------------------------------------------------------------------------


async def test_while_a_run_goes_on_the_answer_is_the_same_and_no_second_one_starts(
    api, worker, looked_at, store_of, a_signed_in_shop
):
    """While it is queued, at work, and between two of its jobs. Then they can ask for another."""
    shop = await a_signed_in_shop(5)
    slow_store = store_of(shop.user_id)

    assert await generate_all(api) == queued(5)
    assert await generate_all(api) == queued(5)
    assert len(worker.waiting) == 1

    at_work = asyncio.create_task(worker.do_next())
    await slow_store.asked.wait()
    assert await generate_all(api) == queued(5)
    assert worker.waiting == []

    slow_store.answers.set()
    await at_work
    assert await generate_all(api) == queued(5)
    (next_job,) = worker.waiting
    # It waits for an hour at most, and the merchant's mark a little longer.
    assert next_job.options == {"expires": 3600, "ignore_result": True, "countdown": None}
    assert worker.redis.marks() == {f"asked:{shop.user_id}": (next_job.kwargs["run_id"], 3660)}

    await worker.do_all()
    assert sorted(looked_at) == sorted(shop.products)  # each of them once
    assert await generate_all(api) == queued(5)
    assert len(worker.waiting) == 1


async def test_a_second_request_does_not_do_the_same_again(
    tasks, api, worker, looked_at, store_of, a_signed_in_shop, session_factory
):
    """A click in another tab, and an hourly job, while the first request is at work."""
    shop = await a_signed_in_shop(2)
    slow_store = store_of(shop.user_id)
    first = asyncio.create_task(generate_all(api))
    await slow_store.asked.wait()

    assert await generate_all(api) == queued(2)
    assert worker.waiting == []
    await tasks._generate_all_recommendations()
    assert "skipped" in await worker.do_next()

    slow_store.answers.set()
    assert (await first)["recommendations_created"] == 2
    assert sorted(looked_at) == sorted(shop.products)
    assert worker.redis.marks() == {}


async def test_a_few_products_wait_too_while_an_hourly_job_is_at_work_on_them(
    tasks, api, worker, store_of, a_signed_in_shop
):
    """It respects the cooldown and leaves products out, so it does not stand for the merchant's own run.
    That one comes back until the other is done."""
    shop = await a_signed_in_shop(2)
    slow_store = store_of(shop.user_id)
    await tasks._generate_all_recommendations()
    hourly = asyncio.create_task(worker.do_next())
    await slow_store.asked.wait()

    assert await generate_all(api) == queued(2)
    (own,) = worker.waiting
    assert "skipped" in await worker.do_next()
    (again,) = worker.waiting
    assert (again.kwargs["run_id"], again.kwargs["until"]) == (own.kwargs["run_id"], own.kwargs["until"])
    assert (again.options["countdown"], again.options.get("priority")) == (30, None)
    assert await generate_all(api) == queued(2)
    assert worker.waiting == [again]

    slow_store.answers.set()
    await hourly
    (result,) = await worker.do_all()
    assert result["products_checked"] == 2
    assert worker.redis.marks() == {}


async def test_the_hourly_jobs_stand_back_for_the_merchants_own_run(tasks, api, worker, looked_at, a_signed_in_shop):
    """It goes before them in the queue as well."""
    await a_signed_in_shop(5)
    await tasks._generate_all_recommendations()
    (hourly,) = worker.waiting
    await generate_all(api)

    await worker.do_next()  # the first three products
    assert hourly in worker.waiting
    assert await worker.do(hourly) == {"skipped": "the merchant has asked for a run"}
    assert len(looked_at) == 3


async def test_a_job_of_a_run_that_another_has_replaced_ends_quietly(api, worker, looked_at, a_signed_in_shop):
    await a_signed_in_shop(5)
    await generate_all(api)
    old = worker.waiting.pop()
    worker.redis.passed += 3660
    await generate_all(api)
    marks = worker.redis.marks()

    assert await worker.do(old) == {"skipped": "the merchant has asked for another run"}

    assert (looked_at, worker.redis.marks(), len(worker.waiting)) == ([], marks, 1)


# ---------------------------------------------------------------------------
# How long it lasts
# ---------------------------------------------------------------------------


async def test_the_run_goes_on_past_the_full_hour_and_ends_after_twelve(
    api, worker, clock, looked_at, a_signed_in_shop
):
    await a_signed_in_shop(8)
    await generate_all(api)
    until = datetime.fromisoformat(worker.waiting[0].kwargs["until"])
    assert timedelta(hours=11, minutes=59) < until - datetime.now(UTC) <= timedelta(hours=12)

    clock.now += timedelta(hours=2)
    await worker.do_next()
    assert (len(looked_at), len(worker.waiting)) == (3, 1)
    assert worker.waiting[0].kwargs["until"] == until.isoformat()

    clock.now = until - timedelta(seconds=40)
    await worker.do_next()
    assert (len(looked_at), worker.waiting) == (5, [])
    assert worker.redis.marks() == {}


async def test_a_request_keeps_its_marks_while_the_store_is_slow(app, api, worker, a_signed_in_shop, monkeypatch):
    """Each product takes 200 s here, and the marks last 330."""
    shop = await a_signed_in_shop(3)
    marks = []
    generate = app.RecommendationService.generate_recommendation

    async def generate_recommendation(self, *args, **kwargs):
        worker.redis.passed += 200
        marks.append(sorted(worker.redis.marks()))
        return await generate(self, *args, **kwargs)

    monkeypatch.setattr(app.RecommendationService, "generate_recommendation", generate_recommendation)
    monkeypatch.setattr(app.generation_routes, "monotonic", lambda: worker.redis.passed)

    await generate_all(api)

    assert marks == [[f"asked:{shop.user_id}", f"at-work:{shop.user_id}"]] * 3


# ---------------------------------------------------------------------------
# What fails
# ---------------------------------------------------------------------------


async def test_a_run_whose_worker_died_can_be_asked_for_again(api, worker, store_of, a_signed_in_shop):
    """The marks end by themselves, once Celery would have killed the job for its time."""
    shop = await a_signed_in_shop(5)
    slow_store = store_of(shop.user_id)
    await generate_all(api)
    dead = asyncio.create_task(worker.do_next())  # it never goes on
    await slow_store.asked.wait()
    await generate_all(api)
    assert worker.waiting == []

    worker.redis.passed += 330

    assert await generate_all(api) == queued(5)
    assert len(worker.waiting) == 1
    dead.cancel()
    await asyncio.gather(dead, return_exceptions=True)


async def test_a_run_the_queue_has_dropped_can_be_asked_for_again(api, worker, a_signed_in_shop):
    """No worker took it within an hour."""
    await a_signed_in_shop(5)
    await generate_all(api)
    worker.waiting.clear()

    worker.redis.passed += 3660
    await generate_all(api)

    assert len(worker.waiting) == 1


@pytest.fixture
def log_lines(app, monkeypatch) -> list[str]:
    lines = []
    for level in ("warning", "error"):
        monkeypatch.setattr(
            app.generation_routes.generation_runs.logger, level, lambda text, *args: lines.append(text % args)
        )
    return lines


@pytest.fixture
def redis_goes_away(app, worker, monkeypatch):
    """redis_goes_away() -> what brings it back."""
    settings = app.generation_routes.generation_runs.settings

    def go():
        monkeypatch.setattr(settings, "REDIS_URL", "redis://:s3cret@127.0.0.1:1/0")
        return lambda: monkeypatch.setattr(settings, "REDIS_URL", worker.redis.url)

    return go


async def test_a_queue_that_does_not_answer_is_said_and_leaves_nothing_behind(
    api, worker, looked_at, log_lines, a_signed_in_shop
):
    shop = await a_signed_in_shop(5)
    worker.takes_jobs = False

    assert await post_generate_all(api) == (503, NOT_STARTED)

    assert (worker.redis.marks(), looked_at) == ({}, [])
    assert log_lines == [f"The run merchant {shop.user_id} asked for could not be queued: OperationalError"]

    worker.takes_jobs = True
    assert await post_generate_all(api) == (200, queued(5))
    assert len(worker.waiting) == 1


async def test_a_run_whose_next_job_cannot_be_queued_can_be_asked_for_again(api, worker, looked_at, a_signed_in_shop):
    await a_signed_in_shop(5)
    await generate_all(api)
    worker.takes_jobs = False

    await worker.do_next()

    assert (len(looked_at), worker.redis.marks()) == (3, {})


async def test_without_redis_a_long_catalogue_is_not_started(
    api, worker, looked_at, a_signed_in_shop, redis_goes_away, log_lines
):
    """Nobody could say whether such a run goes on already."""
    await a_signed_in_shop(5)
    redis_goes_away()

    assert await post_generate_all(api) == (503, NOT_STARTED)

    assert (worker.waiting, looked_at) == ([], [])
    assert log_lines == ["The marks of the recommendation runs could not be asked for: ConnectionError"]


async def test_without_redis_a_few_products_are_worked_on_as_before(
    api, worker, looked_at, a_signed_in_shop, redis_goes_away
):
    shop = await a_signed_in_shop(3)
    redis_goes_away()

    body = await generate_all(api)

    assert (body["recommendations_created"], sorted(looked_at)) == (3, sorted(shop.products))


async def test_the_merchants_run_comes_back_when_redis_does_not_answer_its_job(
    api, worker, looked_at, a_signed_in_shop, redis_goes_away
):
    await a_signed_in_shop(5)
    await generate_all(api)
    comes_back = redis_goes_away()
    assert "skipped" in await worker.do_next()

    (again,) = worker.waiting
    comes_back()
    assert (again.options["countdown"], looked_at) == (30, [])
    assert (await worker.do_next())["products_checked"] == 3


async def test_a_request_that_fails_gives_its_marks_back(app, api, worker, a_signed_in_shop, monkeypatch):
    await a_signed_in_shop(2)

    def broken(db):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(app.generation_routes, "RecommendationService", broken)
    response = await api.client.post("/api/v1/pricing/recommendations/generate-all")

    assert response.status_code == 500
    assert worker.redis.marks() == {}
