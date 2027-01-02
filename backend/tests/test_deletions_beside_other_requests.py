"""
A product goes, by its merchant or with its shop, while another request writes rows that name it (BUG-1059):
one waits for the other, both come to an end, and whoever comes too late gets an answer, not a server error.

On the PostgreSQL of DATABASE_URL when that is a local one (CI's): SQLite has no locks on rows. Each request has a
connection of its own. The first one stops after one of its statements, the second goes on until it waits for a
lock or is through, then the first goes on.
"""

# ruff: noqa: F811

import asyncio
import importlib
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from inspect import unwrap
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.util import await_only
from sqlmodel import SQLModel

import models  # noqa: F401  every table: PostgreSQL checks what a foreign key refers to
from models.alert import AlertConfiguration, AlertType
from models.integration import Integration
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from tests.test_price_kept_once_the_stores_have_it import local_postgres
from tests.test_r3b_guards_cooldown import (  # noqa: F401  fixtures
    _mock_core_config,
    _mock_core_logging,
    a_shop,
    app,
    no_store_reads,
    price_events,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(120)]


class Database:
    """A schema of its own on the local PostgreSQL."""

    def __init__(self, url):
        self.url, self.schema, self.engines = url, f"meet_{uuid4().hex[:12]}", []

    def engine(self, name: str = "", **settings: str):
        server_settings = {"search_path": self.schema, "application_name": f"{self.schema}{name}", **settings}
        engine = create_async_engine(self.url, poolclass=NullPool, connect_args={"server_settings": server_settings})
        self.engines.append(engine)
        return engine

    async def create(self) -> None:
        async with self.engine().begin() as connection:
            await connection.execute(text(f"CREATE SCHEMA {self.schema}"))
            await connection.run_sync(SQLModel.metadata.create_all)

    async def drop(self) -> None:
        async with self.engine().begin() as connection:
            await connection.execute(text(f"DROP SCHEMA {self.schema} CASCADE"))

    async def waits(self, name: str) -> bool:
        """Whether that connection waits for a lock."""
        waiting = "SELECT count(*) FROM pg_stat_activity WHERE application_name = :name AND wait_event_type = 'Lock'"
        async with self.engines[-1].connect() as connection:
            return bool(await connection.scalar(text(waiting), {"name": f"{self.schema}{name}"}))


@pytest.fixture(scope="module")
def database():
    url = local_postgres()
    if url is None:
        pytest.skip("needs a local PostgreSQL in DATABASE_URL")
    database = Database(url)
    asyncio.run(database.create())
    yield database
    asyncio.run(database.drop())


COMMIT = "COMMIT"


class Request:
    """One of the two: what it does with a session, and the statement after which it stops (or its first COMMIT of a change)."""

    def __init__(self, database: Database, name: str, work, stop: str = "never", **settings: str):
        self.name, self.work, self.stop = name, work, stop
        self.stopped, self.goes_on, self.errors = asyncio.Event(), asyncio.Event(), []
        self.has_written = False
        self.engine = database.engine(name, **{"deadlock_timeout": "300ms", **settings})
        event.listen(self.engine.sync_engine, "after_cursor_execute", self._after)
        event.listen(self.engine.sync_engine, "handle_error", self._failed)

    def _after(self, connection, cursor, statement, parameters, context, executemany) -> None:
        self.has_written = self.has_written or statement.startswith(("INSERT", "UPDATE", "DELETE"))
        if re.search(self.stop, " ".join(statement.split())):
            self._stop_here()

    def _after_commit(self, session) -> None:
        if self.stop == COMMIT and self.has_written:
            self._stop_here()

    def _stop_here(self) -> None:
        if not self.stopped.is_set():
            self.stopped.set()
            await_only(self.goes_on.wait())

    def _failed(self, context) -> None:
        self.errors.append(getattr(context.original_exception, "sqlstate", None))

    async def run(self):
        async with AsyncSession(self.engine, expire_on_commit=False) as db:
            event.listen(db.sync_session, "after_commit", self._after_commit)
            try:
                return await self.work(db)
            except Exception as error:
                return error


async def meet(database: Database, first: Request, second: Request) -> tuple:
    """What each gave: its result, or its error."""
    database.engine()  # the one that looks who waits
    one = asyncio.create_task(first.run())
    stopped = asyncio.create_task(first.stopped.wait())
    await asyncio.wait({one, stopped}, return_when=asyncio.FIRST_COMPLETED)
    stopped.cancel()
    two = asyncio.create_task(second.run())
    while not two.done() and not await database.waits(second.name):
        await asyncio.sleep(0.01)
    first.goes_on.set()
    return tuple(await asyncio.gather(one, two))


# ---------------------------------------------------------------------------
# The product, and what names it
# ---------------------------------------------------------------------------


async def a_product_with(sessions, rule_for: str, status: RecommendationStatus) -> SimpleNamespace:
    """A product with a rule (its own, one for two products or one for all), a recommendation and an alert."""
    shop = await a_shop(sessions)
    now = datetime.now(UTC)
    ids = SimpleNamespace(
        user=shop.user_id,
        product=shop.product_id,
        other=uuid4(),
        rule=uuid4(),
        elsewhere=uuid4(),
        recommendation=uuid4(),
    )
    ids.shop = f"shop-{ids.product.hex[:12]}.myshopify.com"
    ids.current_user = SimpleNamespace(id=shop.user_id)
    both = [str(ids.product), str(ids.other)]
    scope = {
        "it": {"product_id": ids.product},
        "two products": {"applies_to_products": both},
        "all products": {"applies_to_all_products": True},
    }[rule_for]
    always = {"user_id": ids.user, "rule_type": RuleType.TIME_BASED, "is_active": True}
    lower = {"action": RuleAction.DECREASE_PERCENT, "action_value": Decimal("2.00"), "cooldown_hours": 1}
    await shop.add(
        Product(id=ids.other, user_id=ids.user, name="Cream", sku=f"C-{ids.other.hex[:8]}", current_price=Decimal("9")),
        PricingRule(id=ids.rule, name="Two percent less", **always, **lower, **scope),
        PricingRule(id=ids.elsewhere, name="For the cream", product_id=ids.other, **always, **lower),
        PriceRecommendation(
            id=ids.recommendation,
            user_id=ids.user,
            product_id=ids.product,
            triggered_rule_id=ids.rule,
            current_price=Decimal("40.00"),
            recommended_price=Decimal("39.20"),
            change_percent=Decimal("-2.00"),
            confidence_score=Decimal("0.90"),
            reasoning="Two percent less",
            factors={},
            status=status,
            valid_until=now + timedelta(hours=-1 if status == RecommendationStatus.EXPIRED else 24),
        ),
        AlertConfiguration(user_id=ids.user, name="Both", alert_type=AlertType.PRICE_APPLIED, product_ids=both),
    )
    async with sessions() as db:
        store = (await db.execute(select(Integration).where(Integration.user_id == ids.user))).scalars().one()
        store.store_url = ids.shop
        await db.commit()
    return ids


async def by_its_merchant(db, ids) -> bool:
    products = importlib.import_module("services.products.product_service")
    return await products.ProductService(db).delete(ids.product, ids.user)


async def with_its_shop(db, ids) -> bool:
    erasure = importlib.import_module("services.integration.shop_erasure")
    return (await erasure.ShopErasureService(db).erase_shop(ids.shop)) is not None


DELETIONS = {"by its merchant": by_its_merchant, "with its shop": with_its_shop}
DELETION_STOPS = [
    r"FROM alert_configurations .*FOR UPDATE",
    r"FROM pricing_rules .*FOR UPDATE",
    r"FROM products .*FOR (NO KEY )?UPDATE",
    r"FROM products .*FOR UPDATE",
    r"FROM price_recommendations .*FOR UPDATE",
    r"^DELETE FROM recommendation_outcomes",
    r"^DELETE FROM price_recommendations",
    r"^(DELETE FROM|UPDATE) pricing_rules",
]


# ---------------------------------------------------------------------------
# The other requests
# ---------------------------------------------------------------------------


def rules():
    return importlib.import_module("api.v1.routes.pricing.rules")


async def a_rule_is_deleted(db, app, ids) -> None:
    await unwrap(rules().delete_rule)(request=None, rule_id=ids.rule, db=db, current_user=ids.current_user)


async def a_rule_is_renamed(db, app, ids) -> None:
    data = rules().PricingRuleUpdate(name="Another name")
    await unwrap(rules().update_rule)(request=None, rule_id=ids.rule, data=data, db=db, current_user=ids.current_user)


async def another_rule_moves_to_it(db, app, ids) -> None:
    data = rules().PricingRuleUpdate(product_id=ids.product)
    await unwrap(rules().update_rule)(
        request=None, rule_id=ids.elsewhere, data=data, db=db, current_user=ids.current_user
    )


async def a_new_recommendation(db, app, ids) -> None:
    service = app.recommendations.RecommendationService(db)
    product = await db.get(Product, ids.product)
    if product is None:
        raise HTTPException(404)  # as the route answers for a product that is gone
    assert await service.generate_recommendation(
        product, ids.user, requested_by_merchant=True, apply_automatically=False
    )


async def an_approval(db, app, ids) -> None:
    await app.approval.ApprovalService(db).approve(ids.recommendation, ids.user)


async def a_rejection(db, app, ids) -> None:
    await app.approval.ApprovalService(db).reject(ids.recommendation, ids.user)


async def what_ran_out(db, app, ids) -> None:
    await importlib.import_module("services.pricing.outcome_service").OutcomeService(db).record_expired()


RULE, PENDING, EXPIRED = r"FROM pricing_rules .*FOR UPDATE", RecommendationStatus.PENDING, RecommendationStatus.EXPIRED
KEPT_RULE, KEPT = r"FROM pricing_rules .*FOR KEY SHARE", r"FROM products .*FOR KEY SHARE"
OUTCOME = r"^INSERT INTO recommendation_outcomes"
ANY = ("it", "two products", "all products")
# What it does: (its recommendation before, the rules it is tried with, where it stops, how it may end for the merchant)
OTHERS = {
    a_rule_is_deleted: (
        PENDING,
        ANY,
        [RULE, r"^UPDATE price_recommendations", r"^UPDATE recommendation_outcomes"],
        {"done", 404},
    ),
    a_rule_is_renamed: (PENDING, ANY, [RULE, r"^UPDATE pricing_rules"], {"done", 404, 409}),
    another_rule_moves_to_it: (PENDING, ("it",), [RULE, r"^UPDATE pricing_rules"], {"done", 404, 409}),
    a_new_recommendation: (
        EXPIRED,
        ANY,
        [r"^UPDATE pricing_rules", r"^INSERT INTO price_recommendations"],
        {"done", 404, 409},
    ),
    an_approval: (PENDING, ("it",), [r"^UPDATE price_recommendations"], {"done", 404, 409}),
    a_rejection: (PENDING, ("it",), [r"^UPDATE price_recommendations", KEPT_RULE, KEPT, OUTCOME], {"done", 404, 409}),
    what_ran_out: (
        EXPIRED,
        ("it",),
        [KEPT_RULE, KEPT, r"FROM price_recommendations .*FOR KEY SHARE", OUTCOME],
        {"done"},
    ),
}
MEETINGS = [
    pytest.param(how, other, rule_for, first, stop, id=f"{how}-{other.__name__}-{rule_for}-{first} first-{number}")
    for how in DELETIONS
    for other, (_, rules_for, stops, _) in OTHERS.items()
    for rule_for in rules_for
    for first, first_stops in (("deletion", DELETION_STOPS), ("other", stops))
    for number, stop in enumerate(first_stops)
]


async def as_an_answer(app, given):
    """What the merchant's browser gets for it."""
    if given is None:
        return "done"
    if isinstance(given, HTTPException):
        return given.status_code
    if isinstance(given, app.approval.ApprovalError) and given.error_code == "NOT_FOUND":
        return 404
    if isinstance(given, SQLAlchemyError):
        handlers = importlib.import_module("core.exception_handlers")
        request = SimpleNamespace(url=SimpleNamespace(path="/"))
        return (await handlers.database_exception_handler(request, given)).status_code
    raise given


async def left_of(sessions, product_id) -> list[int]:
    async with sessions() as db:
        return [
            await db.scalar(select(func.count()).select_from(model).where(column == product_id))
            for model, column in (
                (Product, Product.id),
                (PriceRecommendation, PriceRecommendation.product_id),
                (RecommendationOutcome, RecommendationOutcome.product_id),
                (PricingRule, PricingRule.product_id),
            )
        ]


@pytest.mark.parametrize("how, other, rule_for, first, stop", MEETINGS)
async def test_one_waits_for_the_other(app, database, how, other, rule_for, first, stop):
    status, _, _, may_end = OTHERS[other]
    sessions = async_sessionmaker(database.engine(), class_=AsyncSession, expire_on_commit=False)
    ids = await a_product_with(sessions, rule_for, status)
    stops = {"deletion": "never", "other": "never", first: stop}
    deletion = Request(database, "_deletion", lambda db: DELETIONS[how](db, ids), stops["deletion"])
    another = Request(database, "_other", lambda db: other(db, app, ids), stops["other"])

    if first == "deletion":
        deleted, given = await meet(database, deletion, another)
    else:
        given, deleted = await meet(database, another, deletion)

    assert deleted is True, (deleted, deletion.errors)
    assert deletion.errors == []  # it had to be done only once
    assert "40P01" not in another.errors
    assert await as_an_answer(app, given) in may_end
    if other is what_ran_out:
        assert another.errors == []
    assert await left_of(sessions, ids.product) == [0, 0, 0, 0]


@pytest.mark.parametrize("how", DELETIONS)
@pytest.mark.parametrize("other", OTHERS, ids=lambda other: other.__name__)
async def test_the_deletion_is_through_before_the_other_reads_what_it_has_stored(app, database, how, other):
    """
    The other one has committed, and its row is gone when it reads it again for the answer. On GitHub's busy
    machines that happened by itself (2027-01-01): "Database error", 503 and, in production, a critical alert.
    """
    status, rules_for, _, _ = OTHERS[other]
    sessions = async_sessionmaker(database.engine(), class_=AsyncSession, expire_on_commit=False)
    ids = await a_product_with(sessions, rules_for[0], status)
    another = Request(database, "_other", lambda db: other(db, app, ids), COMMIT)
    deletion = Request(database, "_deletion", lambda db: DELETIONS[how](db, ids))

    given, deleted = await meet(database, another, deletion)

    assert another.stopped.is_set()
    assert (deleted, deletion.errors, another.errors) == (True, [], [])
    reads_nothing_again = other in (a_rule_is_deleted, what_ran_out)
    assert await as_an_answer(app, given) == ("done" if reads_nothing_again else 409)
    assert await left_of(sessions, ids.product) == [0, 0, 0, 0]


# ---------------------------------------------------------------------------
# When it loses all the same
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("how", DELETIONS)
@pytest.mark.parametrize("times", [1, 2])
async def test_a_deletion_that_lost_is_tried_once_more(app, database, how, times):
    """Against whoever takes the two the other way round: PostgreSQL ends the one that waits longer."""
    sessions = async_sessionmaker(database.engine(), class_=AsyncSession, expire_on_commit=False)
    ids = await a_product_with(sessions, "it", PENDING)
    held = {"read": True, "key_share": True}
    recommendation = select(PriceRecommendation.id).where(PriceRecommendation.id == ids.recommendation)
    product = select(Product.id).where(Product.id == ids.product)

    async def the_other_way_round(db) -> str:
        for _ in range(times):
            await db.execute(recommendation.with_for_update(**held))
            for _ in range(500):
                if await database.waits("_deletion"):
                    break
                await asyncio.sleep(0.01)
            await db.execute(product.with_for_update(**held))  # held by the deletion, which waits for the first
            await db.rollback()
        return "done"

    database.engine()
    # PostgreSQL looks for a deadlock once per wait: the circle must be closed within the deletion's two seconds
    lost = "FROM price_recommendations"
    deletion = Request(database, "_deletion", lambda db: DELETIONS[how](db, ids), lost, deadlock_timeout="2s")
    other = Request(database, "_other", the_other_way_round, "FOR KEY SHARE", deadlock_timeout="60s")
    deletion.stopped.set()
    given, deleted = await meet(database, other, deletion)

    assert (given, deletion.errors[:1]) == ("done", ["40P01"])
    if times == 1:
        assert deleted is True
        assert await left_of(sessions, ids.product) == [0, 0, 0, 0]


# ---------------------------------------------------------------------------
# A rule that goes alone
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("other", [a_rejection, what_ran_out], ids=lambda other: other.__name__)
@pytest.mark.parametrize(
    "first, stop",
    [
        ("deletion", RULE),
        ("deletion", r"^UPDATE price_recommendations"),
        ("deletion", r"^UPDATE recommendation_outcomes"),
        ("deletion", r"^DELETE FROM pricing_rules"),
        ("other", KEPT_RULE),
        ("other", OUTCOME),
    ],
)
async def test_a_rule_that_goes_meanwhile_leaves_the_outcome(app, database, other, first, stop):
    """The outcome is stored all the same, without the rule: it was lost when the rule was deleted a moment before."""
    sessions = async_sessionmaker(database.engine(), class_=AsyncSession, expire_on_commit=False)
    ids = await a_product_with(sessions, "all products", OTHERS[other][0])
    stops = {"deletion": "never", "other": "never", first: stop}
    deletion = Request(database, "_deletion", lambda db: a_rule_is_deleted(db, app, ids), stops["deletion"])
    another = Request(database, "_other", lambda db: other(db, app, ids), stops["other"])

    assert await meet(database, *((deletion, another) if first == "deletion" else (another, deletion))) == (None, None)

    assert (deletion.errors, another.errors) == ([], [])
    async with sessions() as db:
        assert await db.get(PricingRule, ids.rule) is None
        query = select(RecommendationOutcome).where(RecommendationOutcome.recommendation_id == ids.recommendation)
        [outcome] = (await db.execute(query)).scalars().all()
    assert (outcome.product_id, outcome.rule_id) == (ids.product, None)


# ---------------------------------------------------------------------------
# What holds without a rule, and the answer to an approval that comes too late
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("how", DELETIONS)
@pytest.mark.parametrize("other", [a_rejection, what_ran_out], ids=lambda other: other.__name__)
@pytest.mark.parametrize("first, stop", [("deletion", r"FROM products .*FOR UPDATE"), ("other", KEPT)])
async def test_an_outcome_without_a_rule_waits_for_its_product(app, database, how, other, first, stop):
    """A recommendation made from a competitor's price names no rule, at which its outcome would wait already."""
    sessions = async_sessionmaker(database.engine(), class_=AsyncSession, expire_on_commit=False)
    ids = await a_product_with(sessions, "it", OTHERS[other][0])
    async with sessions() as db:
        (await db.get(PriceRecommendation, ids.recommendation)).triggered_rule_id = None
        await db.commit()
    stops = {"deletion": "never", "other": "never", first: stop}
    deletion = Request(database, "_deletion", lambda db: DELETIONS[how](db, ids), stops["deletion"])
    another = Request(database, "_other", lambda db: other(db, app, ids), stops["other"])

    if first == "deletion":
        deleted, given = await meet(database, deletion, another)
    else:
        given, deleted = await meet(database, another, deletion)

    assert (deletion if first == "deletion" else another).stopped.is_set()
    assert (deleted, given) == (True, None), (deletion.errors, another.errors)
    assert deletion.errors == []
    assert "40P01" not in another.errors
    assert await left_of(sessions, ids.product) == [0, 0, 0, 0]


@pytest.mark.parametrize("how", DELETIONS)
async def test_an_approval_that_comes_too_late_finds_no_recommendation(app, database, how):
    """It has read the recommendation, and its UPDATE waits for the deletion: the answer for one that is not there."""
    sessions = async_sessionmaker(database.engine(), class_=AsyncSession, expire_on_commit=False)
    ids = await a_product_with(sessions, "it", PENDING)
    deletion = Request(database, "_deletion", lambda db: DELETIONS[how](db, ids), r"^DELETE FROM price_recommendations")
    approval = Request(database, "_other", lambda db: an_approval(db, app, ids))

    deleted, given = await meet(database, deletion, approval)

    assert (deleted, deletion.errors, approval.errors) == (True, [], [])
    assert await as_an_answer(app, given) == 404
