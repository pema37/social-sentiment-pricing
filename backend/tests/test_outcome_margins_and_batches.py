"""
The outcome measurement's margins and batches (workers/tasks/outcome_measurement_tasks.py, 2026-12-24).

  * BUG-934: the sales fetch gives revenue and units only, so no outcome ever had a margin, and
    FeatureEngineer gave an average margin change of 0.0 where nothing was measured;
  * the outcomes a run left due came back in every later batch, which grew by all of them. Those of
    a store that could not answer need no fetch, so nothing watched the time between the batches;
  * two connections or links created in the same instant came in either order, and with them the
    store that stands for a product.

The database, the store and its fixtures are those of tests/test_r3_learning_a_outcome_labels.py.
"""

# ruff: noqa: F811

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.product import Product
from services.integration.shopify_orders import SalesDataUnavailableError
from services.pricing.outcome_measurement import DueCursor, OutcomeMeasurementService
from services.scoring.learning.feature_engineer import FeatureEngineer, OutcomeRecord
from tests.test_outcome_measurement_stores import (  # noqa: F401  fixtures and helpers
    DUE,
    LATE,
    add_store,
    asked,
    link,
    sells,
)
from tests.test_r3_learning_a_outcome_labels import (  # noqa: F401  fixtures and helpers
    USER,
    Sales,
    batches,
    sessions,
    shop,
    store,
    stored,
)
from tests.test_r3b_outcomes_time_and_history import clock  # noqa: F401  fixture
from workers.tasks import outcome_measurement_tasks as tasks

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]


async def costs(sessions, outcome_id, cost: str | None) -> None:
    """The outcome's product, with this cost."""
    product_id = (await stored(sessions, outcome_id)).product_id
    async with sessions() as db:
        db.add(Product(id=product_id, user_id=USER, name="Boots", cost=None if cost is None else Decimal(cost)))
        await db.commit()


def margins(row) -> tuple:
    return (row.margin_before, row.margin_7d_after, row.margin_delta)


# ---------------------------------------------------------------------------
# Margins (BUG-934)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("platform", EcommercePlatform)
async def test_the_margins_of_the_baseline_and_the_window(sessions, shop, store, platform):
    """20 units at a cost of 30.00 in 1000.00, then 22 in 1200.00: 40% and 45% of the revenue."""
    outcome_id = await store("boots", applied_days_ago=DUE)
    await link(sessions, outcome_id, "boots", await add_store(sessions, "https://a.example.com", platform=platform))
    await costs(sessions, outcome_id, "30.00")
    shop.sales[("boots", "before")] = Sales("1000.00", 20)
    shop.sales[("boots", "7d")] = Sales("1200.00", 22)

    assert (await tasks._measure_outcomes("7d"))["measured"] == 1

    row = await stored(sessions, outcome_id)
    assert (row.margin_before, row.margin_7d_after) == (Decimal("0.400"), Decimal("0.450"))
    assert row.margin_delta == pytest.approx(0.05)


@pytest.mark.parametrize("cost", ["no product row", None, "0.00"])
async def test_without_a_cost_no_margin_is_recorded(sessions, shop, store, cost):
    outcome_id = await store("boots", applied_days_ago=DUE)
    if cost != "no product row":
        await costs(sessions, outcome_id, cost)
    sells(shop, "boots")

    assert (await tasks._measure_outcomes("7d"))["measured"] == 1

    assert margins(await stored(sessions, outcome_id)) == (None, None, None)


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        # A week without sales has no margin, and there is no change to give.
        (Sales("0.00", 0), Sales("1000.00", 20), (None, Decimal("0.400"), None)),
        (Sales("1000.00", 20), Sales("0.00", 0), (Decimal("0.400"), None, None)),
        # Sold below cost.
        (Sales("500.00", 20), Sales("600.00", 20), (Decimal("-0.200"), Decimal("0.000"), pytest.approx(0.2))),
        # Almost given away: more than the column holds (numeric(6, 3)); the outcome is measured all the same.
        (Sales("1000.00", 20), Sales("0.01", 20), (Decimal("0.400"), None, None)),
        # The store cannot give the week before.
        (None, Sales("1000.00", 20), (None, Decimal("0.400"), None)),
    ],
)
async def test_a_period_without_a_margin(sessions, shop, store, before, after, expected):
    outcome_id = await store("boots", applied_days_ago=DUE)
    await costs(sessions, outcome_id, "30.00")
    shop.sales[("boots", "before")] = before
    shop.sales[("boots", "7d")] = after

    assert (await tasks._measure_outcomes("7d"))["measured"] == 1

    assert margins(await stored(sessions, outcome_id)) == expected


async def test_the_margin_of_the_30_days(sessions, shop, store):
    outcome_id = await store(
        "boots",
        applied_days_ago=31,
        measurement_status="measured_14d",
        measurement_window_hours=168,
        revenue_before=Decimal("1000.00"),
        units_sold_before=20,
        margin_before=Decimal("0.350"),
        margin_7d_after=Decimal("0.400"),
        margin_delta=0.05,
    )
    await costs(sessions, outcome_id, "30.00")
    shop.sales[("boots", "30d")] = Sales("5000.00", 100)

    assert (await tasks._measure_outcomes("30d"))["measured"] == 1

    row = await stored(sessions, outcome_id)
    assert row.margin_30d_after == Decimal("0.400")
    assert margins(row) == (Decimal("0.350"), Decimal("0.400"), 0.05)  # the earlier ones stay


def a_record(before: float | None, after: float | None) -> OutcomeRecord:
    return OutcomeRecord(
        recommendation_id="r",
        category="Shoes",
        created_at=datetime.now(UTC),
        recommended_price=51.5,
        original_price=50.0,
        recommended_change_pct=0.03,
        confidence_score=0.7,
        action="accepted",
        actual_price_set=51.5,
        merchant_modified_to=None,
        revenue_delta_pct=0.1,
        margin_before=before,
        margin_after=after,
    )


@pytest.mark.parametrize(
    ("one", "average"), [((None, None), None), ((0.4, None), None), ((0.4, 0.4), 0.0), ((0.4, 0.45), 0.05)]
)
async def test_an_average_margin_change_of_nothing_measured_is_none(one, average):
    """Not 0.0, which reads as "unchanged"; an unchanged margin is still 0.0."""
    records = [a_record(*one), a_record(None, None)]
    bands = FeatureEngineer._compute_confidence_bands(records)
    buckets = FeatureEngineer._compute_magnitude_buckets(records)

    for groups in (bands, buckets):
        assert [group.avg_margin_delta for group in groups if group.count] == [average]
        assert {group.avg_margin_delta for group in groups if not group.count} == {None}


# ---------------------------------------------------------------------------
# Batches
# ---------------------------------------------------------------------------


@pytest.fixture
def returned(monkeypatch) -> list[list[uuid.UUID]]:
    """The ids of each batch, with BATCH_SIZE 2."""
    monkeypatch.setattr(tasks, "BATCH_SIZE", 2)
    calls = []
    due = OutcomeMeasurementService.get_outcomes_due_for_measurement

    async def recorded(self, *args, **kwargs):
        rows = await due(self, *args, **kwargs)
        calls.append([row.id for row in rows])
        return rows

    monkeypatch.setattr(OutcomeMeasurementService, "get_outcomes_due_for_measurement", recorded)
    return calls


async def test_the_outcomes_of_a_store_that_cannot_answer_come_once(sessions, shop, store, asked, returned):
    """Three batches of them, then an outcome of another store: it is measured in the same run."""
    waiting = [await store(f"p{n}", applied_days_ago=DUE + 1 - n / 100) for n in range(6)]
    shop.sales[("p0", "before")] = SalesDataUnavailableError(SalesDataUnavailableError.SHOPIFY_ERROR)
    other = await store("sandals", applied_days_ago=DUE)
    await link(sessions, other, "sandals", await add_store(sessions))
    sells(shop, "sandals")

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (1, 0, 6)
    assert returned == [waiting[0:2], waiting[2:4], waiting[4:6], [other], []]
    assert [product for _, product in asked] == ["p0", "sandals", "sandals"]


async def test_the_time_is_checked_between_batches_that_need_no_fetch(sessions, shop, store, clock, returned):
    """The store fails once, late in the run; the others of it need no fetch, whose check would end the run."""
    for n in range(6):
        await store(f"p{n}", applied_days_ago=DUE + 1 - n / 100)
    shop.sales[("p0", "before")] = SalesDataUnavailableError(SalesDataUnavailableError.OUT_OF_TIME)
    clock.fetch = 200  # 40 s of the run's 240 are left, and the longest fetch takes 90

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (0, 0, 2)
    assert len(returned) == 1


async def test_the_legacy_outcomes_come_after_the_others_and_once(sessions, shop, store):
    """Applied in the same instant or not: the id decides between equals."""
    now = datetime.now(UTC)
    at = {"price_applied_at": now - timedelta(days=9)}
    ids = {
        status: sorted(
            [await store(f"{status}{n}", applied_days_ago=9, measurement_status=status, **at) for n in "123"]
        )
        for status in ("decision_recorded", "single_measured")
    }
    late = await store("old", applied_days_ago=20, measurement_status="single_measured")
    expected = [*ids["decision_recorded"], late, *ids["single_measured"]]

    for size in (1, 2, 3, 5, 10):
        came, after = [], None
        async with sessions() as db:
            service = OutcomeMeasurementService(db)
            while rows := await service.get_outcomes_due_for_measurement("7d", batch_size=size, after=after):
                assert len(rows) <= size
                came += [row.id for row in rows]
                after = DueCursor.at(rows[-1])
        assert came == expected, size


async def test_a_late_outcome_is_not_the_cursor(sessions, shop, store, returned):
    """The late ones are tried last in their batch, but the next batch starts after the youngest."""
    for product, days in (("late", LATE), ("one", DUE + 0.2), ("two", DUE + 0.1), ("three", DUE)):
        await store(product, applied_days_ago=days)
        sells(shop, product)

    assert (await tasks._measure_outcomes("7d"))["measured"] == 4
    assert [len(batch) for batch in returned] == [2, 2, 0]


# ---------------------------------------------------------------------------
# The store that stands for a product
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("inserted", [(0, 1), (1, 0)])
@pytest.mark.parametrize("alike", ["stores", "links"])
async def test_stores_and_links_of_one_instant_come_in_one_order(sessions, shop, store, inserted, alike):
    """No link took the price: one store stands for the product, whichever row was written first."""
    outcome_id = await store("boots", applied_days_ago=DUE)
    outcome = await stored(sessions, outcome_id)
    await link(sessions, outcome_id, "boots")
    now = datetime.now(UTC)
    stores = [uuid.UUID(int=n + 1) for n in range(2 if alike == "stores" else 1)]
    async with sessions() as db:
        for n in sorted(range(len(stores)), key=inserted.index):
            db.add(
                Integration(
                    id=stores[n],
                    user_id=USER,
                    platform=EcommercePlatform.SHOPIFY,
                    store_url=f"shop-{n}.myshopify.com",
                    status=IntegrationStatus.ACTIVE,
                    access_token_encrypted=b"not-a-token",
                    created_at=now,
                )
            )
            await db.commit()
        for n in inserted:
            db.add(
                ProductIntegrationLink(
                    id=uuid.UUID(int=n + 1),
                    product_id=outcome.product_id,
                    integration_id=stores[n % len(stores)],
                    external_product_id=f"product-{n}",
                    created_at=now,
                )
            )
            await db.commit()

    async with sessions() as db:
        [chosen] = await tasks._linked_stores(db, outcome)
    assert (chosen.integration.id, chosen.external_product_id) == (stores[0], "product-0")
