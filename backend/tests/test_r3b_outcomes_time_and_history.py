"""
What ends the outcome measurement's work on an outcome, and what leaves it for a later run
(workers/tasks/outcome_measurement_tasks._measure_outcomes): the run's own time, the 60 days of
orders a store returns, and each reason a store cannot answer now.

Fixed 2026-12-21 (review E5, the follow-up of BUG-484, BUG-600 and BUG-618):

  * the run did not watch its time: it went on until Celery's soft limit (270 s) interrupted it,
    wherever it was. It now starts a fetch only when the longest one (MAX_SALES_FETCH_SECONDS)
    still ends within RUN_SECONDS; otherwise the run ends, and what is left stays due;
  * a window older than the store's 60 days of orders was asked for all the same, and the short
    answer was stored as the window's sales. It is not asked for now: the outcome is marked
    failed, which also ends the wait of one that no run got to;
  * the time limit raised while a late outcome was being marked failed was taken for that
    outcome's error, and the run went on;
  * the log had the product's revenue and units.

The database, the store and its fixtures are those of tests/test_r3_learning_a_outcome_labels.py.
They are imported from there, so the tests' parameters of the same names are no redefinition.
"""

# ruff: noqa: F811

from decimal import Decimal

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from core.config import settings
from models.integration import EcommercePlatform, IntegrationStatus
from models.recommendation_outcome import OutcomeLabel
from services.integration.shopify_orders import MAX_SALES_FETCH_SECONDS, SalesDataUnavailableError
from tests.test_outcome_measurement_stores import (  # noqa: F401  fixtures and helpers
    DUE,
    FIRST_STORE,
    LATE,
    add_store,
    asked,
    link,
    sells,
)
from tests.test_r3_learning_a_outcome_labels import (  # noqa: F401  fixtures and helpers
    Sales,
    batches,
    sessions,
    shop,
    store,
    stored,
)
from workers.tasks import outcome_measurement_tasks as tasks

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]

# The fixed texts a SalesDataUnavailableError is raised with.
REASONS = {
    name: reason
    for name, reason in vars(SalesDataUnavailableError).items()
    if name.isupper() and isinstance(reason, str)
}


class Clock:
    """Stands in for time.monotonic in the task module; `fetch` seconds pass in every fetch."""

    def __init__(self, fetch: float):
        self.now = 5000.0
        self.fetch = fetch

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(shop, asked, monkeypatch) -> Clock:
    """The run's clock, and a fetch that takes 60 of its seconds."""
    clock = Clock(fetch=60)
    fetch = shop.fetch_product_sales_data

    async def slow(**request):
        clock.now += clock.fetch
        return await fetch(**request)

    monkeypatch.setattr(shop, "fetch_product_sales_data", slow)
    monkeypatch.setattr(tasks, "monotonic", clock, raising=False)
    return clock


@pytest.fixture
def lines(monkeypatch) -> list[tuple[str, str]]:
    """The (level, text) of every line the task logs."""
    lines: list[tuple[str, str]] = []
    for level in ("debug", "info", "warning", "error"):

        def log(message, *args, level=level, **kwargs):
            lines.append((level, message % args if args else message))

        monkeypatch.setattr(tasks.logger, level, log)
    return lines


# ---------------------------------------------------------------------------
# The run's time
# ---------------------------------------------------------------------------


async def test_the_time_of_a_run_covers_the_two_longest_fetches_of_an_outcome():
    """So a run always gets through its first outcome when its product is in one store, whatever the
    store takes; and the last fetch it starts ends 30 s before Celery's soft limit at the latest."""
    assert 2 * MAX_SALES_FETCH_SECONDS <= tasks.RUN_SECONDS == settings.CELERY_TASK_SOFT_TIME_LIMIT - 30


async def test_a_run_out_of_time_stops_and_what_is_left_stays_due(sessions, shop, store, asked, clock, lines):
    """60 s a fetch: 180 s into the run, 90 s more do not fit in its 240 s, so the second outcome's
    window is not asked for. Before the fix all six fetches were made: 360 s of a 270 s task."""
    outcomes = [await store(product, applied_days_ago=DUE) for product in ("one", "two", "three")]
    for product in ("one", "two", "three"):
        sells(shop, product)

    result = await tasks._measure_outcomes("7d")

    assert result == {"window": "7d", "measured": 1, "failed": 0, "skipped": 1}
    assert [product for _, product in asked] == ["one", "one", "two"]
    rows = [await stored(sessions, outcome_id) for outcome_id in outcomes]
    assert [row.measurement_status for row in rows] == ["measured_7d", "decision_recorded", "decision_recorded"]
    # The baseline read for the second one is not kept without its window.
    assert (rows[1].revenue_before, rows[1].measurement_window_hours) == (Decimal("0"), 0)
    # One line about it, at INFO: no outcome failed, and no store did.
    assert [level for level, line in lines if "time" in line] == ["info"]
    assert {level for level, _ in lines} == {"info"}
    [line] = [line for _, line in lines if "time" in line]
    assert "[7d]" in line
    assert str(outcomes[1]) in line

    # The next run has its own time, from its own start, and measures them.
    clock.fetch = 1
    assert (await tasks._measure_outcomes("7d"))["measured"] == 2


@pytest.mark.parametrize(("baseline_seconds", "measured"), [(150, 1), (150.5, 0)])
async def test_a_fetch_starts_when_the_longest_one_still_fits(shop, store, asked, clock, baseline_seconds, measured):
    """150 s used and 90 for the longest fetch are the run's 240."""
    await store("boots", applied_days_ago=DUE)
    sells(shop, "boots")
    clock.fetch = baseline_seconds

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["skipped"]) == (measured, 1 - measured)
    assert len(asked) == 1 + measured


async def test_a_late_outcome_is_not_marked_failed_for_lack_of_time(sessions, shop, store, asked, clock):
    """Its store was not asked: that the run ended says nothing about its sales."""
    await store("boots", applied_days_ago=DUE)
    late = await store("sandals", applied_days_ago=LATE)
    sells(shop, "boots")
    clock.fetch = 80

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (1, 0, 1)
    assert [product for _, product in asked] == ["boots", "boots"]
    assert (await stored(sessions, late)).measurement_status == "decision_recorded"


async def test_a_run_out_of_time_asks_for_no_further_batch(shop, store, clock, batches):
    """BATCH_SIZE is 2 here, of 5 outcomes."""
    for n in range(5):
        await store(f"p{n}", applied_days_ago=DUE + n / 100)
        sells(shop, f"p{n}")

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["skipped"]) == (1, 1)
    assert batches == [(2, 2)]


@pytest.mark.parametrize(
    ("fetch_seconds", "token_seconds", "tokens"),
    [
        # Each token takes 95 s (a slow refresh): the window's is had 200 s into the run, and its
        # fetch is not started.
        (10, 95, 2),
        # 200 s into the run there is no time for the fetch: its token is not asked for either.
        (200, 0, 1),
    ],
)
async def test_the_time_of_the_stores_token_counts(
    shop, store, asked, clock, monkeypatch, fetch_seconds, token_seconds, tokens
):
    await store("boots", applied_days_ago=DUE)
    sells(shop, "boots")
    clock.fetch = fetch_seconds
    asked_for = []

    async def refresh(db, integration, *, decrypt):
        clock.now += token_seconds
        asked_for.append(integration.store_url)
        return "test-access-token"

    monkeypatch.setattr(tasks, "get_access_token", refresh)

    result = await tasks._measure_outcomes("7d")

    assert (len(asked_for), len(asked)) == (tokens, 1)
    assert (result["measured"], result["failed"], result["skipped"]) == (0, 0, 1)


async def test_the_soft_limit_ends_the_run_while_a_late_outcome_is_marked_failed(sessions, shop, store, monkeypatch):
    """SoftTimeLimitExceeded is an Exception: caught with the errors of the marking, the run went on
    until the hard limit killed the worker process."""
    outcome_id = await store("boots", applied_days_ago=LATE)
    shop.sales[("boots", "before")] = SalesDataUnavailableError(SalesDataUnavailableError.SHOPIFY_ERROR)

    async def interrupted(self, outcome_id, reason=None):
        raise SoftTimeLimitExceeded

    monkeypatch.setattr(tasks.OutcomeMeasurementService, "mark_measurement_failed", interrupted)

    with pytest.raises(SoftTimeLimitExceeded):
        await tasks._measure_outcomes("7d")

    assert (await stored(sessions, outcome_id)).measurement_status == "decision_recorded"


# ---------------------------------------------------------------------------
# The 60 days of orders a store returns
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("window", "status"), [("7d", "decision_recorded"), ("14d", "measured_7d"), ("30d", "measured_14d")]
)
async def test_a_window_the_store_no_longer_returns_whole_is_not_asked_for(
    sessions, shop, store, asked, lines, window, status
):
    """Its first day is out of the store's 60 days: the answer would be short of that day's orders,
    without saying so, and it was stored as the window's sales. The outcome is marked failed."""
    baseline = {"measurement_window_hours": 168, "revenue_before": Decimal("1000.00"), "units_sold_before": 20}
    old = await store("old", applied_days_ago=60.1, measurement_status=status, **baseline)
    young = await store("young", applied_days_ago=59.9, measurement_status=status, **baseline)
    for product in ("old", "young"):
        shop.sales[(product, window)] = Sales("9000.00", 180)

    result = await tasks._measure_outcomes(window)

    assert (result["measured"], result["failed"], result["skipped"]) == (1, 1, 0)
    assert [product for _, product in asked] == ["young"]
    row = await stored(sessions, old)
    assert row.measurement_status == "measurement_failed"
    assert (getattr(row, f"revenue_{window}_after"), getattr(row, f"revenue_lift_{window}")) == (None, None)
    assert (await stored(sessions, young)).measurement_status == f"measured_{window}"
    [reason] = [line for level, line in lines if level == "warning" and "60 days" in line]
    assert f"[{window}]" in reason
    assert str(old) in reason


async def test_an_outcome_no_run_had_time_for_waits_no_longer_than_its_orders(
    sessions, shop, store, asked, monkeypatch
):
    """Lack of time marks nothing failed, so nothing else would end its wait: a run without the time
    for a fetch marks this one failed too, which needs none."""
    outcome_id = await store("boots", applied_days_ago=61)
    sells(shop, "boots")
    monkeypatch.setattr(tasks, "RUN_SECONDS", 0, raising=False)

    result = await tasks._measure_outcomes("7d")

    assert asked == []
    assert (result["measured"], result["failed"], result["skipped"]) == (0, 1, 0)
    assert (await stored(sessions, outcome_id)).measurement_status == "measurement_failed"


# ---------------------------------------------------------------------------
# What waits, and what fails at once
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("period", ["before", "7d"])
@pytest.mark.parametrize("reason", REASONS.values(), ids=REASONS)
async def test_sales_that_cannot_be_read_now_leave_the_outcome_due(sessions, shop, store, asked, lines, reason, period):
    """Whatever the reason, and whichever of its two fetches; the next run measures it."""
    outcome_id = await store("boots", applied_days_ago=DUE)
    sells(shop, "boots")
    shop.sales[("boots", period)] = SalesDataUnavailableError(reason)

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (0, 0, 1)
    row = await stored(sessions, outcome_id)
    assert row.measurement_status == "decision_recorded"
    assert (row.revenue_before, row.measurement_window_hours, row.outcome_label) == (
        Decimal("0"),
        0,
        OutcomeLabel.INCONCLUSIVE,
    )
    [line] = [line for level, line in lines if level == "warning"]
    assert reason in line
    assert str(outcome_id) in line
    assert not [line for level, line in lines if level == "error"]

    sells(shop, "boots")
    assert (await tasks._measure_outcomes("7d"))["measured"] == 1
    assert (await stored(sessions, outcome_id)).outcome_label == OutcomeLabel.POSITIVE


async def test_sales_that_can_never_be_read_mark_the_outcome_failed(sessions, shop, store, asked):
    """The fetch answered None for the window, as for more than 10,000 orders."""
    outcome_id = await store("boots", applied_days_ago=DUE)
    shop.sales[("boots", "before")] = Sales("1000.00", 20)
    shop.sales[("boots", "7d")] = None

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (0, 1, 0)
    assert (await stored(sessions, outcome_id)).measurement_status == "measurement_failed"
    assert (await tasks._measure_outcomes("7d"))["failed"] == 0  # and it is not due again


# ---------------------------------------------------------------------------
# The log
# ---------------------------------------------------------------------------


async def test_the_log_has_ids_and_fixed_reasons_only(sessions, shop, store, lines):
    """Measured, none to be had, an error, too old, a WooCommerce store, a paused one and one that
    refuses the app: no amount, no store address and no exception text in any line."""
    measured, nothing, raised, woo, paused, refused = [
        await store(name, applied_days_ago=DUE) for name in ("sold", "nothing", "raised", "woo", "paused", "refused")
    ]
    old = await store("old", applied_days_ago=70)
    woo_store = await add_store(sessions, "https://woo.example.com", platform=EcommercePlatform.WOOCOMMERCE)
    await link(sessions, woo, "woo", woo_store)
    paused_store = await add_store(sessions, "paused-store.myshopify.com", status=IntegrationStatus.PAUSED)
    await link(sessions, paused, "paused", paused_store)
    await link(sessions, refused, "refused", await add_store(sessions, "refusing-store.myshopify.com"))
    sells(shop, "sold")
    shop.sales[("raised", "before")] = RuntimeError(f"{FIRST_STORE} says: customer jane@example.com")
    shop.sales[("refused", "before")] = SalesDataUnavailableError(SalesDataUnavailableError.CREDENTIALS_REFUSED)

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (1, 4, 2)
    assert (await stored(sessions, measured)).revenue_7d_after == Decimal("1100.00")  # it is on the outcome
    text = "\n".join(line for _, line in lines)
    for left_out in ("myshopify", "woo.example.com", "jane@example.com", "1100.00", "1000.00", "2200 units", "$"):
        assert left_out not in text, left_out
    for outcome_id in (nothing, raised, old, woo, paused, refused):
        assert str(outcome_id) in text
    for reason in (
        "RuntimeError",
        SalesDataUnavailableError.NOT_CONNECTED,
        SalesDataUnavailableError.CREDENTIALS_REFUSED,
    ):
        assert reason in text
