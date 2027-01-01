"""
The automatic applies of one merchant, seen together (step cross, 2026-12-23).

Each step of the round gave the automatic applies a check of its own, on what is committed: the
global cooldown reads the price history, the daily limit counted the APPLIED recommendations. An
apply commits both only once the stores have taken its price. Until then all another job sees of
it is its claim (ApprovalService._claim): the recommendation AUTO_APPROVED, or APPROVED for the
merchant's own apply, with its applied_at set. No check read the claims:

  * two recommendations of one product were applied automatically at once, inside the cooldown.
    The competitor-price check queued a product's generation once per competitor, and the worker's
    processes ran the copies side by side;
  * an apply whose process died after its push left a claim and no history row. For the 30 to 45
    minutes until the claim is given back, the next scheduled generation read the new price from
    the store and changed it again, inside the cooldown;
  * jobs that ran side by side applied more changes than the merchant's daily limit.

Now a claim counts: against the daily limit, for the product's other recommendations, and for the
scheduled generation. The automatic applies of one merchant check and claim one at a time (a lock
on their pricing settings row), or two of them could both check before either claims. The
merchant's own Approve and Apply are held back by none of it (tests/test_r3b_cross_merchant_applies.py).

A price the merchant pushes themselves (POST /integrations/{id}/push-price) carries no claim, and is
committed once the stores have it: an automatic apply that ran meanwhile wrote its own price over it,
in the stores too. Now an apply reads the price again under a lock on the product's row before it
changes it, and an automatic one stops when it is not the price its checks saw.

And a recommendation the daily limit holds back is not a failed apply: it stays PENDING without a
failure note, as when another automatic check holds it back, and a later batch tries it again.

The services, the database, the shop and the paths are those of tests/test_r3b_guards_cooldown.py.
They are imported from there, so the tests' parameters of the same names are no redefinition.
"""

# ruff: noqa: F811

import importlib
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlmodel import select

from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.product import Product
from tests.hourly_run import run_hourly
from tests.test_r3b_guards_cooldown import (  # noqa: F401  fixtures and helpers
    AUTOMATIC_PATHS,
    COOLDOWN,
    GENERATION_PATHS,
    RECOMMENDED,
    Shop,
    _mock_core_config,
    _mock_core_logging,
    a_shop,
    app,
    apply_automatically,
    generate,
    new_recommendations,
    no_store_reads,
    price_events,
    pricing_tasks,
    ready_to_recommend,
    refusals,
    refused_quietly,
    sessions,
    status_for,
    store,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]

PENDING, APPLIED = RecommendationStatus.PENDING, RecommendationStatus.APPLIED
APPROVED, AUTO_APPROVED = RecommendationStatus.APPROVED, RecommendationStatus.AUTO_APPROVED

BEING_APPLIED = "Another recommendation for this product is being applied."
CLAIM_RECOVERED_NOTE = "The last apply did not finish. Review and approve it again."

# The automatic paths that raise what refused the apply; the others log it and go on.
RAISING = ("auto_approve_and_apply", "apply_price(automatic=True)")

# Every path that applies a recommendation: these, and the task that runs the last of them.
STUCK_TASK, APPROVE, APPLY = "the stuck-recommendation task", "the merchant's Approve", "the merchant's Apply"
EVERY_PATH = [*AUTOMATIC_PATHS, STUCK_TASK, APPROVE, APPLY]

# What the text of an exception can carry.
SECRET = "postgresql://app:s3cret@db.internal/ssp"


async def apply_through(path: str, app, pricing_tasks, shop: Shop) -> UUID:
    """A recommendation of the shop's product, 40.00 -> 39.20, applied through `path`: its id."""
    before = {STUCK_TASK: AUTO_APPROVED, APPROVE: PENDING, APPLY: APPROVED}
    recommendation_id = await shop.recommendation(before.get(path) or status_for(path))
    if path == STUCK_TASK:
        assert (await pricing_tasks._apply_stuck_recommendations())["applied"] == 1
    elif path in (APPROVE, APPLY):
        async with shop.sessions() as db:
            service = app.approval.ApprovalService(db)
            if path == APPROVE:
                await service.auto_approve_and_apply(recommendation_id, shop.user_id, automatic=False)
            else:
                await service.apply_price(recommendation_id, shop.user_id)
    else:
        assert await apply_automatically(app, path, shop, recommendation_id) is None
    return recommendation_id


async def batch(app, shop: Shop) -> list[UUID]:
    """The hourly job's automatic applies, none of which may fail: what they applied."""
    async with shop.sessions() as db:
        service = app.approval.ApprovalService(db)
        applied = await service.process_auto_approvals(shop.user_id)
        assert service.last_auto_approval_failures == []
        return [recommendation.id for recommendation in applied]


async def another_product(shop: Shop) -> UUID:
    now = datetime.now(UTC)
    product = Product(
        id=uuid4(),
        user_id=shop.user_id,
        name="Cleanser",
        sku=f"SKU-{uuid4().hex[:8]}",
        current_price=Decimal("40.00"),
        auto_pricing_enabled=True,
        created_at=now,
        updated_at=now,
    )
    await shop.add(product)
    return product.id


def warnings(caplog) -> list[str]:
    """What the services logged as a warning or worse."""
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and "services" in r.name]


async def change(shop: Shop, recommendation_id: UUID, **values) -> None:
    """What another job, or time, makes of a recommendation."""
    async with shop.sessions() as db:
        recommendation = await db.get(PriceRecommendation, recommendation_id)
        for name, value in values.items():
            setattr(recommendation, name, value)
        await db.commit()


async def applied_today(shop: Shop) -> UUID:
    """Another product's recommendation, applied automatically today. (An hour from now, so that
    it is still today's when the test runs across midnight UTC.)"""
    applied_at = datetime.now(UTC) + timedelta(hours=1)
    return await shop.recommendation(APPLIED, product_id=await another_product(shop), applied_at=applied_at)


async def claimed(shop: Shop, status: RecommendationStatus = AUTO_APPROVED, *, minutes_ago=0, **values) -> UUID:
    """A recommendation that an apply has claimed and not finished."""
    return await shop.recommendation(status, applied_at=datetime.now(UTC) - timedelta(minutes=minutes_ago), **values)


# ---------------------------------------------------------------------------
# The daily limit is a refusal, not a failure
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_the_daily_limit_leaves_a_recommendation_pending_and_not_failed(app, sessions, store, caplog, path):
    """The batch noted "Auto-approval failed: Today's limit ..." on it, which the pricing screens
    still showed the next day; the auto-apply after generation logged a failed apply."""
    shop = await a_shop(sessions, max_auto_changes_per_day=1)
    await applied_today(shop)
    recommendation_id = await shop.recommendation(status_for(path))

    with caplog.at_level(logging.INFO):
        error = await apply_automatically(app, path, shop, recommendation_id)

    assert (error and error.error_code) == ("DAILY_LIMIT_REACHED" if path in RAISING else None)
    assert store == []
    assert await shop.stored(recommendation_id) == (PENDING, None, Decimal("40.00"), 0)
    assert warnings(caplog) == []


async def test_nor_does_the_stuck_recommendation_task_count_a_failure(app, sessions, store, pricing_tasks):
    shop = await a_shop(sessions, max_auto_changes_per_day=1)
    await applied_today(shop)
    recommendation_id = await shop.recommendation(AUTO_APPROVED)

    result = await pricing_tasks._apply_stuck_recommendations()

    assert (result["applied"], result["skipped"], result["failed"], result["errors"]) == (0, 1, 0, [])
    assert await shop.stored(recommendation_id) == (PENDING, None, Decimal("40.00"), 0)


async def test_what_the_daily_limit_held_back_is_applied_the_next_day(app, sessions, store):
    shop = await a_shop(sessions, max_auto_changes_per_day=1)
    todays = await applied_today(shop)
    recommendation_id = await shop.recommendation()
    assert await batch(app, shop) == []

    await change(shop, todays, applied_at=datetime.now(UTC) - timedelta(days=1))  # the next day

    assert await batch(app, shop) == [recommendation_id]
    assert store == [Decimal("39.20")]


# ---------------------------------------------------------------------------
# The daily limit counts the automatic applies in progress
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "minutes_ago", "counted"),
    [
        pytest.param(AUTO_APPROVED, 0, True, id="an automatic apply"),
        pytest.param(AUTO_APPROVED, 40, True, id="one that never finished: the store may have its price"),
        pytest.param(APPROVED, 0, False, id="the merchant's apply"),
    ],
)
async def test_the_daily_limit_counts_an_automatic_apply_in_progress(
    app, sessions, store, status, minutes_ago, counted
):
    """Limit 2: one recommendation applied today, one being applied by another job. The worker runs
    four jobs at once, so up to three changes were applied past the limit."""
    shop = await a_shop(sessions, max_auto_changes_per_day=2)
    await applied_today(shop)
    await claimed(shop, status, minutes_ago=minutes_ago, product_id=await another_product(shop))
    recommendation_id = await shop.recommendation()

    error = await apply_automatically(app, "auto_approve_and_apply", shop, recommendation_id)

    assert (error and error.error_code) == ("DAILY_LIMIT_REACHED" if counted else None)
    assert store == ([] if counted else [Decimal("39.20")])


async def test_a_failed_apply_uses_none_of_the_daily_limit(app, sessions, store, monkeypatch):
    """The store refuses the price: the apply gives its claim back, and the next one is tried."""
    shop = await a_shop(sessions, max_auto_changes_per_day=1)
    refused = AsyncMock(return_value={"platform": "shopify", "success": False, "error": "No", "error_code": "X"})
    monkeypatch.setattr(app.ecommerce_push.EcommercePushService, "_push_to_platform", refused)
    recommendation_id = await shop.recommendation()

    codes = []
    for _ in range(2):
        error = await apply_automatically(app, "auto_approve_and_apply", shop, recommendation_id)
        codes.append(error.error_code)

    assert codes == ["ALL_PLATFORMS_FAILED", "ALL_PLATFORMS_FAILED"]
    assert (await shop.stored(recommendation_id))[0] == PENDING


# ---------------------------------------------------------------------------
# One apply of a product at a time
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
@pytest.mark.parametrize(
    ("status", "minutes_ago"),
    [
        pytest.param(AUTO_APPROVED, 0, id="an automatic apply"),
        pytest.param(APPROVED, 0, id="the merchant's apply"),
        pytest.param(AUTO_APPROVED, 40, id="one that never finished"),
    ],
)
async def test_nothing_is_applied_automatically_while_the_products_other_recommendation_is(
    app, sessions, store, refusals, path, status, minutes_ago
):
    """Its price change is in the history only once the stores have taken it: until then the
    cooldown does not see it there."""
    shop = await a_shop(sessions)
    await claimed(shop, status, minutes_ago=minutes_ago)
    recommendation_id = await shop.recommendation(status_for(path))

    error = await apply_automatically(app, path, shop, recommendation_id)

    assert refused_quietly(path, error, BEING_APPLIED), error
    assert refusals == [BEING_APPLIED]
    assert store == []
    assert await shop.stored(recommendation_id) == (PENDING, None, Decimal("40.00"), 0)


async def test_nor_without_a_cooldown(app, sessions, store, refusals):
    """The recommendation was made at the price that the other apply is changing."""
    shop = await a_shop(sessions, global_cooldown_hours=0)
    await claimed(shop)
    recommendation_id = await shop.recommendation()

    assert await batch(app, shop) == []

    assert refusals == [BEING_APPLIED]
    assert await shop.stored(recommendation_id) == (PENDING, None, Decimal("40.00"), 0)


async def test_one_of_the_two_is_applied_once_the_other_apply_has_failed(app, sessions, store):
    """The other apply gave its claim back. The batch applies one, whose change holds the other back."""
    shop = await a_shop(sessions)
    other = await claimed(shop)
    recommendation_id = await shop.recommendation()
    assert await batch(app, shop) == []

    await change(shop, other, status=PENDING, applied_at=None)

    [applied] = await batch(app, shop)
    assert applied in (other, recommendation_id)
    assert store == [Decimal("39.20")]


@pytest.mark.parametrize("other", ["another product's apply", "an approval that waits for its Apply"])
async def test_what_changes_no_price_of_the_product_holds_nothing_back(app, sessions, store, other):
    shop = await a_shop(sessions)
    if other == "another product's apply":
        await claimed(shop, product_id=await another_product(shop))
    else:
        await shop.recommendation(APPROVED, reviewed_hours_ago=1)
    recommendation_id = await shop.recommendation()

    assert await batch(app, shop) == [recommendation_id]
    assert store == [Decimal("39.20")]


async def test_the_price_of_an_apply_that_ends_during_the_checks_is_seen(app, sessions, store, monkeypatch):
    """Without a cooldown only the product's price tells that the recommendation is out of date. It
    is read again after the claims: read before them only, an apply that ends between the two reads
    was in neither."""
    shop = await a_shop(sessions, global_cooldown_hours=0)
    other = await claimed(shop)
    recommendation_id = await shop.recommendation()
    load_product = app.approval.ApprovalService._load_product
    ended = []

    async def load_then_the_other_apply_ends(self, product_id):
        product = await load_product(self, product_id)
        if not ended:
            ended.append(other)
            async with sessions() as db:
                (await db.get(Product, product_id)).current_price = Decimal("39.20")
                (await db.get(PriceRecommendation, other)).status = APPLIED
                await db.commit()
        return product

    monkeypatch.setattr(app.approval.ApprovalService, "_load_product", load_then_the_other_apply_ends)

    error = await apply_automatically(app, "auto_approve_and_apply", shop, recommendation_id)

    assert error is not None and error.message.startswith("The product's price changed"), error
    assert store == []


# ---------------------------------------------------------------------------
# The scheduled generation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("hours", [24, 0], ids=["a cooldown of 24 hours", "no cooldown"])
@pytest.mark.parametrize("path", GENERATION_PATHS)
async def test_no_price_is_recommended_on_schedule_while_one_of_the_product_is_applied(
    app, sessions, store, path, hours
):
    shop = await a_shop(sessions, global_cooldown_hours=hours)
    await ready_to_recommend(shop, path)
    other = await claimed(shop)

    assert await generate(app, shop) is None

    assert await new_recommendations(shop, {other}) == []


@pytest.mark.parametrize("path", GENERATION_PATHS)
async def test_a_generation_the_merchant_starts_meanwhile_is_not_applied_automatically(app, sessions, store, path):
    """It is made, as inside the cooldown, and waits for the merchant, although their thresholds
    would let it through."""
    shop = await a_shop(sessions, auto_approve_min_confidence=Decimal("0.10"))
    await ready_to_recommend(shop, path)
    other = await claimed(shop)

    recommendation = await generate(app, shop, requested_by_merchant=True)

    assert recommendation is not None and recommendation.requires_approval is False
    [created] = await new_recommendations(shop, {other})
    assert (created.status, created.recommended_price, created.rejection_reason) == (PENDING, RECOMMENDED[path], None)
    assert store == []


async def test_an_apply_that_died_after_its_push_is_not_followed_by_another(app, sessions, store, pricing_tasks):
    """The worker process was killed once the store had the new price, 39.20. The next hourly
    generation read it from the store, and lowered it again (38.42) minutes after the change.
    Then the claim is given back, for the merchant."""
    shop = await a_shop(sessions, auto_approve_min_confidence=Decimal("0.10"))
    await shop.rule(last_triggered_hours_ago=2)
    unfinished = await claimed(shop, minutes_ago=10)

    with (
        patch.object(app.price_sync.PriceSyncService, "get_live_price", AsyncMock(return_value=Decimal("39.20"))),
        patch.object(app.price_sync, "emit_price_changed", AsyncMock()),
    ):
        first = await run_hourly(pricing_tasks)
        assert store == []
        await change(shop, unfinished, applied_at=datetime.now(UTC) - timedelta(minutes=31))
        recovery = await pricing_tasks._apply_stuck_recommendations()
        second = await run_hourly(pricing_tasks)

    assert store == []
    assert (recovery["recovered"], recovery["applied"]) == (1, 0)
    for run in (first, second):
        assert (run["recommendations_created"], run["auto_applied"], run["errors"]) == (0, 0, 0)
    # The store's price, and the history row of its sync.
    assert await shop.stored(unfinished) == (PENDING, CLAIM_RECOVERED_NOTE, Decimal("39.20"), 1)


# ---------------------------------------------------------------------------
# The automatic applies of a merchant check and claim one at a time
# ---------------------------------------------------------------------------


@pytest.fixture
def statements(sessions):
    """What the database is sent, in order: the statements, as Postgres gets them, and COMMIT."""
    sent = []
    engine = sessions.kw["bind"].sync_engine

    def executed(_connection, statement, *_):
        sent.append(" ".join(str(statement.compile(dialect=postgresql.dialect())).split()))

    def committed(_connection):
        sent.append("COMMIT")

    event.listen(engine, "before_execute", executed)
    event.listen(engine, "commit", committed)
    yield sent
    event.remove(engine, "before_execute", executed)
    event.remove(engine, "commit", committed)


@pytest.mark.parametrize("path", RAISING)
async def test_the_checks_and_the_claim_are_made_under_one_lock(app, sessions, store, statements, path):
    """SQLite has no row locks: this pins what Postgres is asked. The merchant's settings row is
    locked before the first check, and nothing is committed (which ends the lock) before the claim."""
    shop = await a_shop(sessions, max_auto_changes_per_day=5)
    recommendation_id = await shop.recommendation(status_for(path))
    statements.clear()

    assert await apply_automatically(app, path, shop, recommendation_id) is None

    [lock] = [n for n, sql in enumerate(statements) if "FROM pricing_settings" in sql and sql.endswith("FOR UPDATE")]
    claim = next(n for n, sql in enumerate(statements) if sql.startswith("UPDATE price_recommendations"))
    checks = ("SELECT count(", "FROM products", "FROM price_history")
    assert not [sql for sql in statements[:lock] if any(check in sql for check in checks)]
    assert all(any(check in sql for sql in statements[lock:claim]) for check in checks)
    assert "COMMIT" not in statements[lock:claim]
    assert statements[claim + 1] == "COMMIT"


REFUSED_BY = {
    "the daily limit": "DAILY_LIMIT_REACHED",
    "an automatic check": "REQUIRES_REVIEW",
    "the price bounds": "OUT_OF_BOUNDS",
    "another job's claim": "APPLY_IN_PROGRESS",
}


@pytest.mark.parametrize("refused_by", REFUSED_BY)
@pytest.mark.parametrize("path", RAISING)
async def test_a_refused_apply_ends_the_lock(app, sessions, store, path, refused_by):
    """Its transaction is over when it raises: the job may go on for minutes, pushing other prices."""
    shop = await a_shop(sessions, max_auto_changes_per_day=1 if refused_by == "the daily limit" else 0)
    recommendation_id = await shop.recommendation(status_for(path))
    if refused_by == "the daily limit":
        await applied_today(shop)
    elif refused_by == "an automatic check":
        await shop.price_change(ChangeReason.MANUAL, hours_ago=1)
    elif refused_by == "the price bounds":
        async with sessions() as db:
            (await db.get(Product, shop.product_id)).min_price = Decimal("39.50")
            await db.commit()

    async with sessions() as db:
        as_read_here = await db.get(PriceRecommendation, recommendation_id)
        if refused_by == "another job's claim":  # made since this job read the recommendation
            await change(shop, recommendation_id, status=AUTO_APPROVED, applied_at=datetime.now(UTC))
            assert as_read_here.applied_at is None
        service = app.approval.ApprovalService(db)
        with pytest.raises(app.approval.ApprovalError) as refused:
            if path == "auto_approve_and_apply":
                await service.auto_approve_and_apply(recommendation_id, shop.user_id)
            else:
                await service.apply_price(recommendation_id, shop.user_id, automatic=True)
        assert not db.in_transaction()

    assert refused.value.error_code == REFUSED_BY[refused_by]
    assert store == []


# ---------------------------------------------------------------------------
# An automatic apply changes no price but the one it checked
# ---------------------------------------------------------------------------

THE_MERCHANTS = Decimal("45.00")
PRICE_CHANGED = "The product's price changed since this recommendation was made (40.00 then, 45.00 now)"


async def set_by_the_merchant(shop: Shop) -> None:
    """A price the merchant pushed (POST /integrations/{id}/push-price), 45.00, and its history row:
    committed together once the stores have the price. Until then no check sees it."""
    async with shop.sessions() as db:
        (await db.get(Product, shop.product_id)).current_price = THE_MERCHANTS
        db.add(
            PriceHistory(
                user_id=shop.user_id,
                product_id=shop.product_id,
                old_price=Decimal("40.00"),
                new_price=THE_MERCHANTS,
                change_percent=Decimal("12.50"),
                change_reason=ChangeReason.MANUAL.value,
            )
        )
        await db.commit()


@pytest.fixture
def meanwhile(app, monkeypatch):
    """meanwhile(what): `what` is awaited once, when the next apply has made its claim: after its
    checks, before it changes the price."""
    to_do = []
    claim = app.approval.ApprovalService._claim

    async def claim_then_the_rest(self, *args, **kwargs):
        claimed_at = await claim(self, *args, **kwargs)
        while to_do:
            await to_do.pop()()
        return claimed_at

    monkeypatch.setattr(app.approval.ApprovalService, "_claim", claim_then_the_rest)
    return to_do.append


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_a_price_the_merchant_sets_meanwhile_is_kept(app, sessions, store, meanwhile, caplog, path):
    """The stores were sent 45.00, then 39.20, and the product was left at 39.20, both inside the
    cooldown. The recommendation is refused as one whose price had changed before the checks."""
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation(status_for(path))
    meanwhile(lambda: set_by_the_merchant(shop))

    with caplog.at_level(logging.INFO):
        error = await apply_automatically(app, path, shop, recommendation_id)

    assert refused_quietly(path, error, PRICE_CHANGED), error
    assert store == []
    assert await shop.stored(recommendation_id) == (PENDING, None, THE_MERCHANTS, 1)
    async with sessions() as db:
        assert not await app.approval.being_applied(db, shop.product_id, shop.user_id)
    assert warnings(caplog) == []


async def test_the_stuck_recommendation_task_keeps_it_too(app, sessions, store, meanwhile, pricing_tasks):
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation(AUTO_APPROVED)
    meanwhile(lambda: set_by_the_merchant(shop))

    result = await pricing_tasks._apply_stuck_recommendations()

    assert (result["applied"], result["skipped"], result["failed"], result["errors"]) == (0, 1, 0, [])
    assert store == []
    assert await shop.stored(recommendation_id) == (PENDING, None, THE_MERCHANTS, 1)


@pytest.mark.parametrize("path", GENERATION_PATHS)
async def test_the_generation_goes_on_after_a_refusal_that_late(app, sessions, store, meanwhile, path):
    """The claim is given back in a session rolled back, which expires every object loaded in it: what
    the callers read next (generate-all, the hourly job) would raise MissingGreenlet."""
    shop = await a_shop(sessions, auto_approve_min_confidence=Decimal("0.10"))
    await ready_to_recommend(shop, path)
    meanwhile(lambda: set_by_the_merchant(shop))

    async with sessions() as db:
        product = await db.get(Product, shop.product_id)
        service = app.recommendations.RecommendationService(db)
        recommendation = await service.generate_recommendation(product, shop.user_id)

        assert (recommendation.status, recommendation.recommended_price) == (PENDING, RECOMMENDED[path])
        assert product.current_price == THE_MERCHANTS
    assert store == []


async def test_the_price_of_a_recommendation_the_merchant_applies_meanwhile_is_kept(app, sessions, store, meanwhile):
    """Another one of the product, approved after the automatic apply had looked for such an apply."""
    shop = await a_shop(sessions)
    theirs = await shop.recommendation(recommended_price=Decimal("38.00"), change_percent=Decimal("-5.00"))
    recommendation_id = await shop.recommendation()

    async def the_merchant_approves_theirs():
        async with sessions() as db:
            await app.approval.ApprovalService(db).auto_approve_and_apply(theirs, shop.user_id, automatic=False)

    meanwhile(the_merchant_approves_theirs)

    error = await apply_automatically(app, "auto_approve_and_apply", shop, recommendation_id)

    assert (error and error.error_code) == "REQUIRES_REVIEW"
    assert store == [Decimal("38.00")]
    assert (await shop.stored(theirs))[0] == APPLIED
    assert await shop.stored(recommendation_id) == (PENDING, None, Decimal("38.00"), 1)


@pytest.mark.parametrize("path", [APPROVE, APPLY])
async def test_the_merchants_own_apply_is_made_all_the_same(app, sessions, store, meanwhile, pricing_tasks, path):
    """They asked for this price: a price changed since holds back automatic applies only. The
    history row names the price it replaced; it named the one from before the other change."""
    shop = await a_shop(sessions)
    meanwhile(lambda: set_by_the_merchant(shop))

    applied = await apply_through(path, app, pricing_tasks, shop)

    assert store == [Decimal("39.20")]
    assert await shop.stored(applied) == (APPLIED, None, Decimal("39.20"), 2)
    async with sessions() as db:
        query = select(PriceHistory).where(PriceHistory.recommendation_id == applied)
        [row] = (await db.execute(query)).scalars().all()
    assert (row.old_price, row.new_price, row.change_percent) == (THE_MERCHANTS, Decimal("39.20"), Decimal("-12.89"))


@pytest.mark.parametrize("path", [*RAISING, APPROVE, APPLY])
async def test_the_price_is_read_again_under_the_products_lock(app, sessions, store, statements, pricing_tasks, path):
    """What Postgres is asked, since SQLite has no row locks: after the claim, before anything is
    written, and until the commit that ends the apply, the product's row is locked as the change of
    its price locks it. (FOR UPDATE would also keep out new rows that refer to the product, for as
    long as the stores are called.)"""
    await apply_through(path, app, pricing_tasks, await a_shop(sessions))

    claim = next(n for n, sql in enumerate(statements) if sql.startswith("UPDATE price_recommendations"))
    assert statements[claim + 1] == "COMMIT"
    after_the_claim = statements[claim + 2 :]
    apply = after_the_claim[: after_the_claim.index("COMMIT")]  # the outcome, stored after it, keeps the product too
    [lock] = [n for n, sql in enumerate(apply) if "FROM products" in sql and " FOR " in sql]
    assert after_the_claim[lock].endswith("FOR NO KEY UPDATE")
    assert not [sql for sql in after_the_claim[:lock] if sql.startswith(("UPDATE", "INSERT", "COMMIT"))]
    change = next(n for n, sql in enumerate(after_the_claim) if sql.startswith("UPDATE products"))
    assert lock < change < after_the_claim.index("COMMIT")


# ---------------------------------------------------------------------------
# Every apply starts the cooldown, once
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", EVERY_PATH)
async def test_every_apply_leaves_one_history_row_that_starts_the_cooldown(
    app, sessions, store, refusals, pricing_tasks, path
):
    """Under the owner, with the reason the cooldown reads: no path escapes the cooldown, and none
    is counted twice."""
    shop = await a_shop(sessions)

    applied = await apply_through(path, app, pricing_tasks, shop)

    async with sessions() as db:
        [row] = (await db.execute(select(PriceHistory))).scalars().all()
    assert (row.user_id, row.product_id, row.recommendation_id) == (shop.user_id, shop.product_id, applied)
    assert (row.old_price, row.new_price) == (Decimal("40.00"), Decimal("39.20"))
    assert row.change_reason == ChangeReason.RECOMMENDATION_APPLIED.value

    refusals.clear()
    following = await shop.recommendation(current_price=Decimal("39.20"), recommended_price=Decimal("38.42"))
    assert await batch(app, shop) == []
    assert refusals == [COOLDOWN]
    assert await shop.stored(following) == (PENDING, None, Decimal("39.20"), 1)
    assert store == [Decimal("39.20")]


# ---------------------------------------------------------------------------
# The competitor-price check
# ---------------------------------------------------------------------------


@pytest.fixture
def queued(pricing_tasks, monkeypatch):
    """The generations the competitor-price check queues: (product id, user id)."""
    sent = []
    monkeypatch.setattr(
        pricing_tasks,
        "generate_recommendation_for_product",
        SimpleNamespace(delay=lambda *arguments: sent.append(arguments)),
    )
    return sent


async def test_the_competitor_check_queues_a_product_once(sessions, pricing_tasks, queued):
    """It queued one generation per competitor, and the worker's processes ran them side by side."""
    shop = await a_shop(sessions)
    for price in ("60.00", "55.00", "30.00", "40.50"):  # the last is within 5 % of ours
        await shop.competitor_price(price)

    result = await pricing_tasks._check_competitor_prices()

    assert queued == [(str(shop.product_id), str(shop.user_id))]
    assert result == {"competitor_products_checked": 4, "significant_changes": 3}


async def test_the_competitor_check_leaves_an_inactive_product_alone(sessions, pricing_tasks, queued):
    """As the hourly generation and "Generate all" do."""
    shop = await a_shop(sessions)
    await shop.competitor_price("60.00")
    async with sessions() as db:
        (await db.get(Product, shop.product_id)).is_active = False
        await db.commit()

    result = await pricing_tasks._check_competitor_prices()

    assert queued == []
    assert result == {"competitor_products_checked": 1, "significant_changes": 0}


# ---------------------------------------------------------------------------
# What the logs keep of an unexpected error: its type
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["RecommendationService._try_auto_apply", "CompetitorFallbackService._try_auto_apply"])
async def test_the_auto_apply_logs_an_unexpected_error_by_its_type(app, sessions, caplog, monkeypatch, path):
    """The text of a database error carries SQL and its parameters, or the server's address."""
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation()
    failing = AsyncMock(side_effect=ConnectionError(SECRET))
    monkeypatch.setattr(app.approval.ApprovalService, "auto_approve_and_apply", failing)

    with caplog.at_level(logging.INFO):
        assert await apply_automatically(app, path, shop, recommendation_id) is None

    assert "ConnectionError" in caplog.text
    assert SECRET not in caplog.text


async def test_the_generation_logs_a_failed_signal_read_by_its_type(app, sessions, caplog, monkeypatch):
    shop = await a_shop(sessions)
    failing = AsyncMock(side_effect=ConnectionError(SECRET))
    monkeypatch.setattr(app.recommendations.SignalProcessor, "gather_signals", failing)

    with caplog.at_level(logging.INFO):
        await generate(app, shop)

    assert "ConnectionError" in caplog.text
    assert SECRET not in caplog.text


async def test_a_decision_that_cannot_be_recorded_is_logged_by_its_type(
    app, sessions, store, pricing_tasks, caplog, monkeypatch
):
    """The apply stands: the store has the price."""
    outcomes = importlib.import_module("services.pricing.outcome_service")
    failing = AsyncMock(side_effect=ConnectionError(SECRET))
    monkeypatch.setattr(outcomes.OutcomeService, "record_merchant_decision", failing)
    shop = await a_shop(sessions)

    with caplog.at_level(logging.INFO):
        applied = await apply_through("auto_approve_and_apply", app, pricing_tasks, shop)

    assert (await shop.stored(applied))[0] == APPLIED
    assert "ConnectionError" in caplog.text
    assert SECRET not in caplog.text
