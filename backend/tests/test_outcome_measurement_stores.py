"""
Which store the outcome measurement asks for an outcome's sales, and what it does when that
store cannot answer (workers/tasks/outcome_measurement_tasks._measure_outcomes).

BUG-600 (fixed 2026-12-16): an outcome whose store cannot answer now (SalesDataUnavailableError)
stays due for the next nightly run and costs the run one fetch, not one per outcome of the store;
it is marked failed once its window ended more than MAX_LATE_DAYS ago, and comes last in its
batch from then on.

BUG-618 (fixed 2026-12-21): the sales were asked of the merchant's first active store, whichever
it was. With two stores, the other store's products had "no link" there and their outcomes were
marked failed for good. So were the outcomes due while the store's token could not be refreshed
(for one failed request: BUG-496 made tokens expire), or while the store was not connected. And
one store that could not answer held up the merchant's other stores.

The fixtures, the SQLite database and FakeShop are those of tests/test_r3_learning_a_outcome_labels.py.
They are imported from there, so the tests' parameters of the same names are no redefinition.
"""

# ruff: noqa: F811

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import Mock

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from cryptography.fernet import InvalidToken
from sqlalchemy import delete, select

from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.recommendation_outcome import OutcomeLabel
from services.integration.exceptions import CredentialsInvalidError
from services.integration.shopify_orders import SalesDataUnavailableError
from services.integration.token_manager import TokenRefreshUnavailableError
from tests.test_r3_learning_a_outcome_labels import (  # noqa: F401  fixtures and helpers
    USER,
    Sales,
    sessions,
    shop,
    store,
    stored,
)
from workers.tasks import outcome_measurement_tasks as tasks

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]

FIRST_STORE = "label-tests.myshopify.com"  # the `store` fixture's
SECOND_STORE = "second-store.myshopify.com"

# The run measures an outcome's window (7 days) from the day it ends, for MAX_LATE_DAYS (3) more.
DUE = 8
LATE = 11

CANNOT_ANSWER = SalesDataUnavailableError(SalesDataUnavailableError.SHOPIFY_ERROR)


def sells(shop, product: str) -> None:
    """`product` sold for 1000.00 in the week before its price change and 1100.00 in the week after."""
    shop.sales[(product, "before")] = Sales("1000.00", 2000)
    shop.sales[(product, "7d")] = Sales("1100.00", 2200)


@pytest.fixture
def asked(shop, monkeypatch) -> list[tuple[str, str]]:
    """The (store, product) of every fetch the task made."""
    calls: list[tuple[str, str]] = []
    fetch = shop.fetch_product_sales_data

    async def recorded(**request):
        calls.append((request["store_url"], request["external_product_id"]))
        return await fetch(**request)

    monkeypatch.setattr(shop, "fetch_product_sales_data", recorded)
    return calls


async def add_store(
    sessions,
    store_url: str = SECOND_STORE,
    *,
    user_id: uuid.UUID = USER,
    platform: EcommercePlatform = EcommercePlatform.SHOPIFY,
    status: IntegrationStatus = IntegrationStatus.ACTIVE,
) -> uuid.UUID:
    """Another store, added after the `store` fixture's."""
    async with sessions() as db:
        integration = Integration(
            user_id=user_id,
            platform=platform,
            store_url=store_url,
            status=status,
            access_token_encrypted=b"not-a-token",
            created_at=datetime.now(UTC) + timedelta(minutes=1),
        )
        db.add(integration)
        await db.commit()
        return integration.id


async def first_store(sessions) -> uuid.UUID:
    """The id of the `store` fixture's store."""
    async with sessions() as db:
        return (await db.execute(select(Integration.id).where(Integration.store_url == FIRST_STORE))).scalar_one()


ASKS_TO_RECONNECT = (IntegrationStatus.ERROR, CredentialsInvalidError.DEFAULT_MESSAGE)


async def state(sessions) -> tuple[IntegrationStatus, str | None]:
    """Of the merchant's only store."""
    async with sessions() as db:
        integration = (await db.execute(select(Integration))).scalar_one()
        return integration.status, integration.error_message


async def set_status(sessions, integration_id: uuid.UUID, status: IntegrationStatus) -> None:
    async with sessions() as db:
        (await db.get(Integration, integration_id)).status = status
        await db.commit()


async def link(sessions, outcome_id, product: str, *integration_ids, sync_enabled: bool = True) -> None:
    """The outcome's product is linked, as `product`, to these stores and no other."""
    product_id = (await stored(sessions, outcome_id)).product_id
    async with sessions() as db:
        await db.execute(delete(ProductIntegrationLink).where(ProductIntegrationLink.product_id == product_id))
        for integration_id in integration_ids:
            db.add(
                ProductIntegrationLink(
                    product_id=product_id,
                    integration_id=integration_id,
                    external_product_id=product,
                    sync_enabled=sync_enabled,
                )
            )
        await db.commit()


# ---------------------------------------------------------------------------
# A store that cannot answer now (BUG-600)
# ---------------------------------------------------------------------------


async def test_a_store_that_cannot_answer_is_asked_once_and_its_outcomes_wait(sessions, shop, store, asked):
    outcomes = [await store(product, applied_days_ago=DUE) for product in ("one", "two", "three")]
    shop.sales[("one", "before")] = CANNOT_ANSWER

    result = await tasks._measure_outcomes("7d")

    assert result == {"window": "7d", "measured": 0, "failed": 0, "skipped": 3}
    assert asked == [(FIRST_STORE, "one")]
    for outcome_id in outcomes:
        assert (await stored(sessions, outcome_id)).measurement_status == "decision_recorded"

    # The next run, the store answering again: all three are measured.
    for product in ("one", "two", "three"):
        sells(shop, product)
    assert (await tasks._measure_outcomes("7d"))["measured"] == 3


@pytest.mark.parametrize(
    ("applied_days_ago", "status", "counted"),
    [
        (9.9, "decision_recorded", "skipped"),  # its window ended 2.9 days ago
        (10.1, "measurement_failed", "failed"),  # 3.1 days ago
    ],
)
async def test_an_outcome_waits_three_days_for_its_store(sessions, shop, store, applied_days_ago, status, counted):
    outcome_id = await store("slow", applied_days_ago=applied_days_ago)
    shop.sales[("slow", "before")] = CANNOT_ANSWER

    result = await tasks._measure_outcomes("7d")

    assert (await stored(sessions, outcome_id)).measurement_status == status
    assert (result["failed"], result["skipped"]) == ((1, 0) if counted == "failed" else (0, 1))


async def test_a_late_outcome_does_not_hold_up_the_others_of_its_store(sessions, shop, store, asked):
    """The oldest outcome's sales are never read in time (its product sells too much for one fetch).
    Asked first, it would leave the store's other outcomes unasked in every nightly run."""
    late = await store("bestseller", applied_days_ago=LATE)
    due = await store("steady", applied_days_ago=DUE)
    shop.sales[("bestseller", "before")] = SalesDataUnavailableError(SalesDataUnavailableError.OUT_OF_TIME)
    sells(shop, "steady")

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (1, 1, 0)
    assert [product for _, product in asked] == ["steady", "steady", "bestseller"]
    assert (await stored(sessions, due)).outcome_label == OutcomeLabel.POSITIVE
    assert (await stored(sessions, late)).measurement_status == "measurement_failed"


# ---------------------------------------------------------------------------
# The store asked is the one the product is linked to (BUG-618)
# ---------------------------------------------------------------------------


async def test_each_of_a_merchants_stores_is_asked_for_its_own_products(sessions, shop, store, asked):
    """Before the fix the second store's outcome was marked failed: the first store has no link to it."""
    first = await store("boots", applied_days_ago=DUE)
    second = await store("sandals", applied_days_ago=DUE)
    await link(sessions, second, "sandals", await add_store(sessions))
    sells(shop, "boots")
    sells(shop, "sandals")

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"]) == (2, 0)
    assert sorted(set(asked)) == [(FIRST_STORE, "boots"), (SECOND_STORE, "sandals")]
    for outcome_id in (first, second):
        assert (await stored(sessions, outcome_id)).outcome_label == OutcomeLabel.POSITIVE


async def test_a_store_that_cannot_answer_does_not_hold_up_the_merchants_other_store(sessions, shop, store, asked):
    """The other store's outcome is late: before the fix it was marked failed without being asked for."""
    waiting = await store("boots", applied_days_ago=DUE)
    late = await store("sandals", applied_days_ago=LATE)
    await link(sessions, late, "sandals", await add_store(sessions))
    shop.sales[("boots", "before")] = CANNOT_ANSWER
    sells(shop, "sandals")

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (1, 0, 1)
    assert (await stored(sessions, waiting)).measurement_status == "decision_recorded"
    assert (await stored(sessions, late)).measurement_status == "measured_7d"


@pytest.mark.parametrize(
    ("first_status", "second", "asked_store"),
    [
        # Two connected stores: the one added first.
        (IntegrationStatus.ACTIVE, {}, FIRST_STORE),
        (IntegrationStatus.ERROR, {}, SECOND_STORE),
        (IntegrationStatus.DISCONNECTED, {}, SECOND_STORE),
        (IntegrationStatus.DISCONNECTED, {"status": IntegrationStatus.ERROR}, SECOND_STORE),
        # A Shopify store before a WooCommerce store.
        (IntegrationStatus.ERROR, {"platform": EcommercePlatform.WOOCOMMERCE}, FIRST_STORE),
    ],
)
async def test_the_store_asked_when_the_product_is_in_two(
    sessions, shop, store, asked, first_status, second, asked_store
):
    outcome_id = await store("boots", applied_days_ago=DUE)
    first_id = await first_store(sessions)
    second_id = await add_store(sessions, **second)
    # Linked to the second store first: the order of the links does not decide.
    await link(sessions, outcome_id, "boots", second_id, first_id)
    await set_status(sessions, first_id, first_status)
    sells(shop, "boots")

    assert (await tasks._measure_outcomes("7d"))["measured"] == 1

    assert set(asked) == {(asked_store, "boots")}


async def test_a_product_without_a_store_to_ask_is_marked_failed(sessions, shop, store, asked):
    """No link, a link the merchant turned off, and another merchant's store: waiting would not change
    any of them."""
    names = ("unlinked", "link-off", "not-his")
    outcomes = {name: await store(name, applied_days_ago=DUE) for name in names}
    await link(sessions, outcomes["unlinked"], "unlinked")
    await link(sessions, outcomes["link-off"], "link-off", await first_store(sessions), sync_enabled=False)
    await link(sessions, outcomes["not-his"], "not-his", await add_store(sessions, user_id=uuid.uuid4()))
    for name in names:
        sells(shop, name)

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (0, 3, 0)
    assert asked == []
    for outcome_id in outcomes.values():
        assert (await stored(sessions, outcome_id)).measurement_status == "measurement_failed"


# ---------------------------------------------------------------------------
# A store that is not connected, or whose token cannot be used now (BUG-618)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [IntegrationStatus.PAUSED, IntegrationStatus.DISCONNECTED])
async def test_the_outcomes_of_a_store_that_is_not_connected_wait_for_it(sessions, shop, store, asked, status):
    due = await store("boots", applied_days_ago=DUE)
    late = await store("sandals", applied_days_ago=LATE)
    sells(shop, "boots")
    first_id = await first_store(sessions)
    await set_status(sessions, first_id, status)

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (0, 1, 1)
    assert asked == []
    assert (await stored(sessions, late)).measurement_status == "measurement_failed"

    await set_status(sessions, first_id, IntegrationStatus.ACTIVE)
    assert (await tasks._measure_outcomes("7d"))["measured"] == 1
    assert (await stored(sessions, due)).measurement_status == "measured_7d"


async def test_credentials_lost_between_the_baseline_and_its_window_save_neither(
    sessions, shop, store, asked, monkeypatch
):
    """The store's new state is committed at once, and half a measurement must not go with it."""
    outcome_id = await store("boots", applied_days_ago=DUE)
    sells(shop, "boots")
    readable_once = Mock(side_effect=["test-access-token", ValueError("Token decryption failed")])
    monkeypatch.setattr(tasks, "decrypt_token", readable_once)

    assert (await tasks._measure_outcomes("7d"))["skipped"] == 1

    assert asked == [(FIRST_STORE, "boots")]
    assert await state(sessions) == ASKS_TO_RECONNECT
    row = await stored(sessions, outcome_id)
    assert (row.measurement_status, row.measurement_window_hours) == ("decision_recorded", 0)
    assert (row.revenue_before, row.units_sold_before) == (Decimal("0"), 0)


@pytest.mark.parametrize(
    "error",
    [
        TokenRefreshUnavailableError(store_url=FIRST_STORE, integration_id="i"),
        CredentialsInvalidError(store_url=FIRST_STORE, integration_id="i"),
        InvalidToken("ciphertext"),
        ValueError("the store's address is no shop"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_the_outcomes_of_a_store_whose_token_cannot_be_used_wait_for_it(
    sessions, shop, store, asked, monkeypatch, error
):
    """The token was refused or could not be refreshed once: before the fix every outcome due that
    night was marked failed for good."""
    lines = []
    for level in ("info", "warning", "error"):
        monkeypatch.setattr(tasks.logger, level, lambda message, *args, **kwargs: lines.append(message % args))
    outcomes = [await store(product, applied_days_ago=DUE) for product in ("boots", "sandals")]
    for product in ("boots", "sandals"):
        sells(shop, product)
    tried = []

    async def refuse(db, integration, *, decrypt):
        tried.append(integration.store_url)
        raise error

    with monkeypatch.context() as patched:
        patched.setattr(tasks, "get_access_token", refuse)
        result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (0, 0, 2)
    assert (tried, asked) == ([FIRST_STORE], [])
    for outcome_id in outcomes:
        assert (await stored(sessions, outcome_id)).measurement_status == "decision_recorded"
    # The log names the error's type, never its text.
    assert any(type(error).__name__ in line for line in lines)
    assert not any(str(error) in line for line in lines)
    # Only a reconnect helps one that is refused, and only a store in ERROR can be reconnected (BUG-012).
    refused = isinstance(error, CredentialsInvalidError)
    assert await state(sessions) == (ASKS_TO_RECONNECT if refused else (IntegrationStatus.ACTIVE, None))

    assert (await tasks._measure_outcomes("7d"))["measured"] == 2


async def test_a_store_whose_saved_token_cannot_be_read_asks_to_be_reconnected(
    sessions, shop, store, asked, monkeypatch
):
    """It stayed ACTIVE until the next health poll. The outcome waits, and what it has got so far stays."""

    def unreadable(ciphertext):
        raise ValueError("Token decryption failed")

    monkeypatch.setattr(tasks, "decrypt_token", unreadable)
    outcome_id = await store("boots", applied_days_ago=DUE)

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"], asked) == (0, 0, 1, [])
    assert await state(sessions) == ASKS_TO_RECONNECT
    assert (await stored(sessions, outcome_id)).measurement_status == "decision_recorded"


# ---------------------------------------------------------------------------
# Celery's time limit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("where", ["token", "sales"])
async def test_the_time_limit_ends_the_run(sessions, shop, store, asked, monkeypatch, where):
    """SoftTimeLimitExceeded is an Exception raised wherever the code is: caught with an outcome's
    errors, the run went on until the hard limit killed the worker process."""
    outcomes = [await store(product, applied_days_ago=DUE) for product in ("boots", "sandals")]
    sells(shop, "sandals")
    if where == "token":

        async def interrupted(db, integration, *, decrypt):
            raise SoftTimeLimitExceeded

        monkeypatch.setattr(tasks, "get_access_token", interrupted)
    else:
        shop.sales[("boots", "before")] = SoftTimeLimitExceeded()

    with pytest.raises(SoftTimeLimitExceeded):
        await tasks._measure_outcomes("7d")

    assert asked == ([] if where == "token" else [(FIRST_STORE, "boots")])
    for outcome_id in outcomes:
        assert (await stored(sessions, outcome_id)).measurement_status == "decision_recorded"
