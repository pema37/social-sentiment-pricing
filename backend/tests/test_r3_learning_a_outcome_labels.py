"""
Outcome labels are written when the 7-day measurement window completes (fixed 2026-12-11).

Every outcome kept outcome_label INCONCLUSIVE, for two reasons:

  * nothing wrote the label after a window was measured: record_merchant_decision creates the
    row INCONCLUSIVE, OutcomeMeasurementService.record_window_measurement fills the window's
    revenue, units and revenue_lift_*, and record_outcome (the only code that computed a label,
    with _calculate_outcome) refuses once the decision's row exists;
  * the row record_merchant_decision makes has no baseline (revenue_before 0, units 0,
    measurement_window_hours 0), so revenue_lift_* stayed None too, and a label computed
    against that empty baseline would have called every sale growth.

Now the 7d/14d/30d measurement task (workers/tasks/outcome_measurement_tasks._measure_outcomes):

  * fetches a baseline when the row has none: the product's sales in the 7 days before the
    price was applied (not when those days are older than the 60 days of orders the
    read_orders scope reaches: an empty answer there would read as "no sales");
  * labels the outcome from its 7-day window with OutcomeService._calculate_outcome, the rule
    record_outcome uses (0.7 x revenue change + 0.3 x unit change; POSITIVE at +0.02 or more,
    NEGATIVE at -0.02 or less, NEUTRAL between; INCONCLUSIVE when both periods sold fewer than
    3 units), on periods of equal length: the baseline is scaled to the window, as
    _calculate_lift scales it for revenue_lift_*, so the label and the lift come from the same
    comparison. Without a baseline, or with a baseline week that sold nothing, the label stays
    INCONCLUSIVE (score 0), as the lift stays None;
  * labels an outcome once (review fix, 2026-12-11): only the 7-day window labels, only an
    outcome still INCONCLUSIVE (a conclusive label record_outcome wrote from its own 48-hour
    comparison is kept), and only when the window starts within the 60 days of orders the store
    returns (since 2026-12-21 an older window is not measured at all: the outcome is marked
    failed). The 14- and 30-day windows record their revenue, units and lift and keep the label:
    until BUG-484 was fixed the store's sales fetch stopped at 1,000 orders of the whole store,
    so for a store with more than about 33 orders a day the 30-day window came back short
    against a complete 7-day baseline, and a flat product would have been relabelled NEGATIVE;
  * records baseline, window and label in one commit; an outcome that raises is rolled back and
    left for the next run, instead of being fetched again in the same run (the loop asked for
    the same failing row forever, until the task's time limit). Each batch asks for the 50
    outcomes after the last one of the batch before.

The database is SQLite in memory (aiosqlite) with recommendation_outcomes, integrations,
product_integration_links and products created from the real model metadata, with stand-ins for what the
models get from Postgres (JSONB, UUID, timestamptz). Replaced: the task's session maker (the
test database), ShopifyService and WooCommerceService (FakeShop below) and decrypt_token.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import DateTime
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

import models  # noqa: F401  -- every table, so the foreign keys resolve
from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.product import Product
from models.recommendation_outcome import OutcomeLabel, RecommendationOutcome
from services.pricing.outcome_service import OutcomeService
from workers.tasks import outcome_measurement_tasks as tasks

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

pytestmark = pytest.mark.timeout(180)

USER = uuid.UUID("2f9c1d7e-5a4b-4c3d-8e2f-1a0b9c8d7e6f")


# ---------------------------------------------------------------------------
# SQLite stand-ins for what the models get from Postgres
# (as in tests/test_price_apply_guards.py)
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


class _TimestampTZ(SQLITE_DATETIME):
    """DateTime(timezone=True) the way Postgres timestamptz behaves: store UTC, return aware UTC."""

    def bind_processor(self, dialect):
        process = super().bind_processor(dialect)

        def to_utc(value):
            if isinstance(value, datetime) and value.tzinfo is not None:
                value = value.astimezone(UTC)
            return process(value)

        return to_utc if self.timezone else process

    def result_processor(self, dialect, coltype):
        process = super().result_processor(dialect, coltype)

        def as_utc(value):
            value = process(value)
            return value if value is None else value.replace(tzinfo=UTC)

        return as_utc if self.timezone else process


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Sales:
    revenue: str
    units: int
    currency: str | None = None  # WooCommerce's answer names it


class LoopedBack(BaseException):
    """Raised by FakeShop when the task asks again for a period that already failed in this run."""


class FakeShop:
    """Stands in for ShopifyService: answers fetch_product_sales_data from `sales`.

    sales[(product, period)] is Sales, None (the store returned nothing) or an exception to
    raise. The period is "before" for a request that ends at or before the price change,
    otherwise the request's length ("7d", "14d", "30d"). Every request is recorded."""

    def __init__(self):
        self.sales: dict[tuple[str, str], object] = {}
        self.applied_at: dict[str, datetime] = {}
        self.requests: list[tuple[str, str, datetime, datetime]] = []

    def period(self, product: str, start: datetime, end: datetime) -> str:
        if end <= self.applied_at[product]:
            return "before"
        return f"{round((end - start) / timedelta(days=1))}d"

    def asked(self, product: str, period: str) -> list[tuple[datetime, datetime]]:
        return [(start, end) for name, kind, start, end in self.requests if name == product and kind == period]

    async def fetch_product_sales_data(
        self, store_url, access_token, external_product_id, created_at_min, created_at_max
    ) -> dict | None:
        start, end = datetime.fromisoformat(created_at_min), datetime.fromisoformat(created_at_max)
        period = self.period(external_product_id, start, end)
        if isinstance(self.sales.get((external_product_id, period)), Exception) and self.asked(
            external_product_id, period
        ):
            raise LoopedBack(f"{external_product_id} {period} asked for again in the same run")
        self.requests.append((external_product_id, period, start, end))
        answer = self.sales.get((external_product_id, period))
        if isinstance(answer, Exception):
            raise answer
        if answer is None:
            return None
        sales = {"revenue": Decimal(answer.revenue), "units": answer.units}
        return sales if answer.currency is None else {**sales, "currency": answer.currency}


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    tables = [model.__table__ for model in (RecommendationOutcome, Integration, ProductIntegrationLink, Product)]
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=tables)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def shop(monkeypatch, sessions):
    shop = FakeShop()
    monkeypatch.setattr(tasks, "get_task_session_maker", lambda: sessions)
    monkeypatch.setattr(tasks, "ShopifyService", lambda: shop)
    monkeypatch.setattr(tasks, "WooCommerceService", lambda: shop)
    monkeypatch.setattr(tasks, "decrypt_token", lambda ciphertext: "test-access-token")
    return shop


@pytest_asyncio.fixture
async def store(sessions, shop):
    """add(product, applied_days_ago, **outcome fields) -> outcome id: an outcome of USER whose
    product is linked to USER's active Shopify store as `product`."""
    async with sessions() as db:
        integration = Integration(
            user_id=USER,
            platform=EcommercePlatform.SHOPIFY,
            store_url="label-tests.myshopify.com",
            status=IntegrationStatus.ACTIVE,
            access_token_encrypted=b"not-a-token",
        )
        db.add(integration)
        await db.commit()
        integration_id = integration.id

    async def add(product: str, applied_days_ago: float, **fields) -> uuid.UUID:
        applied_at = datetime.now(UTC) - timedelta(days=applied_days_ago)
        shop.applied_at[product] = applied_at
        product_id = uuid.uuid4()
        # As record_merchant_decision writes an applied decision: no baseline yet.
        values = {
            "user_id": USER,
            "recommendation_id": uuid.uuid4(),
            "product_id": product_id,
            "price_before": Decimal("50.00"),
            "price_after": Decimal("55.00"),
            "price_change_percent": Decimal("10.00"),
            "original_confidence": Decimal("0.72"),
            "merchant_decision": "accepted",
            "measurement_status": "decision_recorded",
            "measurement_window_hours": 0,
            "revenue_before": Decimal("0"),
            "units_sold_before": 0,
            "outcome_score": Decimal("0"),
            "outcome_label": OutcomeLabel.INCONCLUSIVE,
            "price_applied_at": applied_at,
            "decided_at": applied_at,
            "measured_at": applied_at,
            "created_at": applied_at,
        }
        values.update(fields)
        async with sessions() as db:
            outcome = RecommendationOutcome(**values)
            db.add(outcome)
            db.add(
                ProductIntegrationLink(
                    product_id=product_id, integration_id=integration_id, external_product_id=product
                )
            )
            await db.commit()
            return outcome.id

    return add


async def stored(sessions, outcome_id) -> RecommendationOutcome:
    async with sessions() as db:
        return await db.get(RecommendationOutcome, outcome_id)


# ---------------------------------------------------------------------------
# A window's label
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_measured_7_day_window_is_labelled_against_the_week_before(sessions, shop, store):
    """Revenue +10% and units +10% on the week before: score 0.10, POSITIVE."""
    outcome_id = await store("grew", applied_days_ago=8)
    shop.sales[("grew", "before")] = Sales("100000.00", 2000)
    shop.sales[("grew", "7d")] = Sales("110000.00", 2200)

    result = await tasks._measure_outcomes("7d")

    row = await stored(sessions, outcome_id)
    assert result["measured"] == 1
    assert row.measurement_status == "measured_7d"
    assert row.outcome_label == OutcomeLabel.POSITIVE
    assert row.outcome_score == Decimal("0.10")
    assert row.revenue_lift_7d == 10.0
    # The baseline: the 7 days before the price change.
    assert (row.revenue_before, row.units_sold_before, row.measurement_window_hours) == (
        Decimal("100000.00"),
        2000,
        168,
    )
    assert row.avg_daily_sales_before == Decimal("285.71")
    [(start, end)] = shop.asked("grew", "before")
    assert end < shop.applied_at["grew"] <= end + timedelta(seconds=1)
    assert start == shop.applied_at["grew"] - timedelta(days=7)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("after", "label", "score", "lift"),
    [
        (Sales("9000000.00", 160_000), OutcomeLabel.NEGATIVE, Decimal("-0.13"), -10.0),  # -0.1 x 0.7 - 0.2 x 0.3
        (Sales("10100000.00", 200_000), OutcomeLabel.NEUTRAL, Decimal("0.01"), 1.0),  # +0.01 x 0.7
        (Sales("10500000.00", 150_000), OutcomeLabel.NEGATIVE, Decimal("-0.04"), 5.0),  # revenue up, units down more
        (Sales("11000000.00", 200_000), OutcomeLabel.POSITIVE, Decimal("0.07"), 10.0),  # units flat: 0.7 x lift/100
    ],
)
async def test_the_label_is_record_outcomes_rule_on_the_same_comparison_as_the_lift(
    sessions, shop, store, after, label, score, lift
):
    outcome_id = await store("p", applied_days_ago=8)
    shop.sales[("p", "before")] = Sales("10000000.00", 200_000)
    shop.sales[("p", "7d")] = after

    await tasks._measure_outcomes("7d")

    row = await stored(sessions, outcome_id)
    assert (row.outcome_label, row.outcome_score, row.revenue_lift_7d) == (label, score, lift)
    # The same numbers through record_outcome's rule, on periods of the same length.
    assert OutcomeService(db=None)._calculate_outcome(
        Decimal("10000000.00"), Decimal(after.revenue), 200_000, after.units, Decimal("10.00")
    ) == (score, label)


@pytest.mark.asyncio
async def test_a_small_shops_ups_and_downs_are_no_verdict(sessions, shop, store):
    """4 sales fewer than 20 the week before were NEGATIVE (BUG-741). Chance explains them; the lift is still shown."""
    outcome_id = await store("small", applied_days_ago=8)
    shop.sales[("small", "before")] = Sales("1000.00", 20)
    shop.sales[("small", "7d")] = Sales("900.00", 16)

    await tasks._measure_outcomes("7d")

    row = await stored(sessions, outcome_id)
    assert (row.outcome_label, row.outcome_score) == (OutcomeLabel.INCONCLUSIVE, Decimal("0"))
    assert row.revenue_lift_7d == -10.0


@pytest.mark.asyncio
async def test_too_few_sales_in_both_periods_is_inconclusive(sessions, shop, store):
    outcome_id = await store("quiet", applied_days_ago=8)
    shop.sales[("quiet", "before")] = Sales("100.00", 2)
    shop.sales[("quiet", "7d")] = Sales("60.00", 1)

    await tasks._measure_outcomes("7d")

    row = await stored(sessions, outcome_id)
    assert row.outcome_label == OutcomeLabel.INCONCLUSIVE
    assert row.outcome_score == Decimal("0")
    assert row.revenue_lift_7d == -40.0


@pytest.mark.asyncio
async def test_without_a_baseline_sales_are_not_read_as_growth(sessions, shop, store):
    """The store answers nothing for the week before: no lift, and the label stays INCONCLUSIVE
    (against an empty baseline, 30 units sold would have scored 1.0, POSITIVE)."""
    outcome_id = await store("no-before", applied_days_ago=8)
    shop.sales[("no-before", "before")] = None
    shop.sales[("no-before", "7d")] = Sales("1500.00", 30)

    await tasks._measure_outcomes("7d")

    row = await stored(sessions, outcome_id)
    assert row.measurement_status == "measured_7d"
    assert row.revenue_7d_after == Decimal("1500.00")
    assert row.revenue_lift_7d is None
    assert (row.outcome_label, row.outcome_score) == (OutcomeLabel.INCONCLUSIVE, Decimal("0"))
    assert row.measurement_window_hours == 0


@pytest.mark.asyncio
async def test_a_baseline_beyond_the_stores_60_days_of_orders_is_not_asked_for(sessions, shop, store):
    outcome_id = await store("old", applied_days_ago=58)
    shop.sales[("old", "7d")] = Sales("1500.00", 30)

    await tasks._measure_outcomes("7d")

    row = await stored(sessions, outcome_id)
    assert shop.asked("old", "before") == []
    assert row.measurement_status == "measured_7d"
    assert (row.outcome_label, row.revenue_lift_7d) == (OutcomeLabel.INCONCLUSIVE, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("window", "applied_days_ago", "status", "label_at_7d", "score_at_7d", "window_sales", "lift"),
    [
        # Labelled POSITIVE at 7 days; the 14 days come back 10% under the baseline scaled to them
        # (2000.00 and 40 units). Before the review fix this relabelled the outcome NEGATIVE, -0.10.
        ("14d", 15, "measured_7d", OutcomeLabel.POSITIVE, Decimal("0.10"), Sales("1800.00", 36), -10.0),
        # The reviewer's case: flat sales in a store with about 40 orders a day. The 7 days before and
        # the 7 days after are complete (280 orders each); the 30 days are 1,200 orders, of which the
        # store's sales fetch returns 1,000, so 83% of the window's sales (3571.43 and 71 units
        # against 4285.71 and 85.7 scaled). Before the fix: relabelled NEGATIVE, -0.17.
        ("30d", 31, "measured_14d", OutcomeLabel.NEUTRAL, Decimal("0.00"), Sales("3571.43", 71), -16.67),
    ],
)
async def test_a_later_window_records_its_lift_and_keeps_the_7_day_label(
    sessions, shop, store, window, applied_days_ago, status, label_at_7d, score_at_7d, window_sales, lift
):
    outcome_id = await store(
        "later",
        applied_days_ago=applied_days_ago,
        measurement_status=status,
        measurement_window_hours=168,
        revenue_before=Decimal("1000.00"),
        units_sold_before=20,
        outcome_score=score_at_7d,
        outcome_label=label_at_7d,
    )
    shop.sales[("later", window)] = window_sales

    result = await tasks._measure_outcomes(window)

    row = await stored(sessions, outcome_id)
    assert result["measured"] == 1
    assert row.measurement_status == f"measured_{window}"
    assert getattr(row, f"revenue_lift_{window}") == lift
    assert (row.outcome_label, row.outcome_score) == (label_at_7d, score_at_7d)
    assert shop.asked("later", "before") == []


@pytest.mark.asyncio
async def test_a_conclusive_label_record_outcome_wrote_is_kept(sessions, shop, store):
    """record_outcome labelled the outcome from its own 48-hour comparison (NEGATIVE, -0.05). The
    7-day window records its lift (+10%) and leaves that label: an outcome is labelled once."""
    outcome_id = await store(
        "manual-labelled",
        applied_days_ago=8,
        measurement_window_hours=48,
        revenue_before=Decimal("300.00"),
        units_sold_before=6,
        outcome_score=Decimal("-0.05"),
        outcome_label=OutcomeLabel.NEGATIVE,
    )
    shop.sales[("manual-labelled", "7d")] = Sales("1155.00", 21)

    await tasks._measure_outcomes("7d")

    row = await stored(sessions, outcome_id)
    assert row.measurement_status == "measured_7d"
    assert row.revenue_lift_7d == 10.0
    assert (row.outcome_label, row.outcome_score) == (OutcomeLabel.NEGATIVE, Decimal("-0.05"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("applied_days_ago", "status", "label", "score", "requests"),
    [
        # The whole window is within the 60 days.
        (59, "measured_7d", OutcomeLabel.POSITIVE, Decimal("0.07"), 1),
        # Its first day is beyond them (review E5, 2026-12-21: it was measured, without a label).
        (61, "measurement_failed", OutcomeLabel.INCONCLUSIVE, Decimal("0"), 0),
    ],
)
async def test_a_7_day_window_beyond_the_stores_60_days_of_orders_is_not_measured(
    sessions, shop, store, applied_days_ago, status, label, score, requests
):
    """A 48-hour baseline is on the row (record_outcome, inconclusive), so the baseline guard does
    not apply; the window's own start decides. The 59-day window is measured and labelled. The
    61-day one is not asked for: the store would leave its first day's orders out of the answer
    without saying so. Its outcome is marked failed (review E5, 2026-12-21; until then the short
    answer was recorded as the window's sales, without a label)."""
    outcome_id = await store(
        "late",
        applied_days_ago=applied_days_ago,
        measurement_window_hours=48,
        revenue_before=Decimal("60000.00"),
        units_sold_before=1200,
    )
    shop.sales[("late", "7d")] = Sales("231000.00", 4200)

    await tasks._measure_outcomes("7d")

    row = await stored(sessions, outcome_id)
    assert row.measurement_status == status
    assert (row.outcome_label, row.outcome_score) == (label, score)
    assert len(shop.asked("late", "7d")) == requests


@pytest.mark.asyncio
async def test_a_baseline_week_without_sales_does_not_label(sessions, shop, store):
    """The store answers 0 sales for the week before. The lift is None (no revenue to compare
    with), and so is the label: against nothing, 3 units sold scored 1.00, POSITIVE."""
    outcome_id = await store("slow", applied_days_ago=8)
    shop.sales[("slow", "before")] = Sales("0.00", 0)
    shop.sales[("slow", "7d")] = Sales("150.00", 3)

    await tasks._measure_outcomes("7d")

    row = await stored(sessions, outcome_id)
    assert row.measurement_status == "measured_7d"
    assert (row.revenue_before, row.units_sold_before, row.measurement_window_hours) == (Decimal("0.00"), 0, 168)
    assert row.revenue_lift_7d is None
    assert (row.outcome_label, row.outcome_score) == (OutcomeLabel.INCONCLUSIVE, Decimal("0"))


@pytest.mark.asyncio
async def test_a_48_hour_baseline_of_the_manual_path_is_scaled_to_the_window(sessions, shop, store):
    """record_outcome's rows: 60,000.00 and 1,200 units over 48 hours is 210,000.00 and 4,200 units a week.
    This one's own label is INCONCLUSIVE, so the 7-day window labels it (a conclusive one is kept:
    test_a_conclusive_label_record_outcome_wrote_is_kept)."""
    outcome_id = await store(
        "manual",
        applied_days_ago=8,
        measurement_status="single_measured",
        measurement_window_hours=48,
        revenue_before=Decimal("60000.00"),
        units_sold_before=1200,
    )
    shop.sales[("manual", "7d")] = Sales("231000.00", 4200)

    await tasks._measure_outcomes("7d")

    row = await stored(sessions, outcome_id)
    assert (row.outcome_label, row.outcome_score, row.revenue_lift_7d) == (OutcomeLabel.POSITIVE, Decimal("0.07"), 10.0)
    assert shop.asked("manual", "before") == []


@pytest.mark.asyncio
async def test_two_days_before_say_less_than_a_week(sessions, shop, store):
    """The same lift on half the sales. A week before would be enough for a verdict; two days vary by more."""
    outcome_id = await store(
        "two-days",
        applied_days_ago=8,
        measurement_status="single_measured",
        measurement_window_hours=48,
        revenue_before=Decimal("30000.00"),
        units_sold_before=600,
    )
    shop.sales[("two-days", "7d")] = Sales("115500.00", 2100)

    await tasks._measure_outcomes("7d")

    row = await stored(sessions, outcome_id)
    assert (row.outcome_label, row.outcome_score) == (OutcomeLabel.INCONCLUSIVE, Decimal("0"))
    assert row.revenue_lift_7d == 10.0


@pytest.mark.asyncio
async def test_a_rejected_decision_is_not_measured_or_labelled(sessions, shop, store):
    outcome_id = await store(
        "rejected", applied_days_ago=8, merchant_decision="rejected", measurement_status="measured_30d"
    )

    result = await tasks._measure_outcomes("7d")

    row = await stored(sessions, outcome_id)
    assert result["measured"] == 0
    assert shop.requests == []
    assert row.outcome_label == OutcomeLabel.INCONCLUSIVE


# ---------------------------------------------------------------------------
# An outcome that raises
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_outcome_that_raises_is_rolled_back_and_left_for_the_next_run(sessions, shop, store):
    """Its baseline was fetched, its window raised: nothing of it is kept, it is not asked for
    again in this run (before 2026-12-11 the loop fetched it again and again), and the outcome
    after it is still measured."""
    failing = await store("flaky", applied_days_ago=9)
    measured = await store("steady", applied_days_ago=8)
    shop.sales[("flaky", "before")] = Sales("1000.00", 20)
    shop.sales[("flaky", "7d")] = RuntimeError("store timed out")
    shop.sales[("steady", "before")] = Sales("100000.00", 2000)
    shop.sales[("steady", "7d")] = Sales("110000.00", 2200)

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"]) == (1, 1)
    assert len(shop.asked("flaky", "7d")) == 1
    row = await stored(sessions, failing)
    assert row.measurement_status == "decision_recorded"  # due again in the next run
    assert (row.revenue_before, row.measurement_window_hours) == (Decimal("0"), 0)
    assert row.outcome_label == OutcomeLabel.INCONCLUSIVE
    assert (await stored(sessions, measured)).outcome_label == OutcomeLabel.POSITIVE


@pytest.mark.asyncio
async def test_the_error_is_logged_by_its_type_only(sessions, shop, store, monkeypatch):
    lines = []
    monkeypatch.setattr(tasks.logger, "error", lambda message, *args, **kwargs: lines.append(message % args))
    await store("flaky", applied_days_ago=8)
    shop.sales[("flaky", "before")] = Sales("1000.00", 20)
    shop.sales[("flaky", "7d")] = RuntimeError("token test-access-token was rejected")

    await tasks._measure_outcomes("7d")

    assert len(lines) == 1
    assert "RuntimeError" in lines[0]
    assert "test-access-token" not in lines[0]


# ---------------------------------------------------------------------------
# Batches
# ---------------------------------------------------------------------------


@pytest.fixture
def batches(monkeypatch):
    """The (batch_size, rows returned) of each get_outcomes_due_for_measurement call, with BATCH_SIZE 2."""
    monkeypatch.setattr(tasks, "BATCH_SIZE", 2)
    calls: list[tuple[int, int]] = []
    due = tasks.OutcomeMeasurementService.get_outcomes_due_for_measurement

    async def counted(self, window, batch_size=100, after=None):
        rows = await due(self, window, batch_size=batch_size, after=after)
        calls.append((batch_size, len(rows)))
        return rows

    monkeypatch.setattr(tasks.OutcomeMeasurementService, "get_outcomes_due_for_measurement", counted)
    return calls


@pytest.mark.asyncio
async def test_each_batch_asks_for_batch_size_outcomes(sessions, shop, store, batches):
    """Measured outcomes are no longer due, so they do not widen the next batch (review fix,
    2026-12-11: the batches grew by every outcome tried, 2, 4, 8, 11, ...)."""
    for n in range(9):
        await store(f"p{n}", applied_days_ago=8 + n / 100)
        shop.sales[(f"p{n}", "before")] = Sales("1000.00", 20)
        shop.sales[(f"p{n}", "7d")] = Sales("1100.00", 22)

    result = await tasks._measure_outcomes("7d")

    assert result["measured"] == 9
    assert batches == [(2, 2), (2, 2), (2, 2), (2, 2), (2, 1), (2, 0)]


@pytest.mark.asyncio
async def test_an_outcome_that_raised_does_not_come_back_in_the_next_batches(sessions, shop, store, batches):
    """The oldest outcome raises and stays due: the next batches start after it (until 2026-12-24 it
    came back in each, which asked for one more), and it is not asked for again (FakeShop raises
    LoopedBack if it is)."""
    await store("flaky", applied_days_ago=9)
    shop.sales[("flaky", "before")] = Sales("1000.00", 20)
    shop.sales[("flaky", "7d")] = RuntimeError("store timed out")
    for n in range(4):
        await store(f"p{n}", applied_days_ago=8 + n / 100)
        shop.sales[(f"p{n}", "before")] = Sales("1000.00", 20)
        shop.sales[(f"p{n}", "7d")] = Sales("1100.00", 22)

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"]) == (4, 1)
    assert batches == [(2, 2), (2, 2), (2, 1), (2, 0)]
