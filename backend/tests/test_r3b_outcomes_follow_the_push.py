"""
The sales that measure an outcome are those of the stores that took its price
(workers/tasks/outcome_measurement_tasks._linked_stores).

An applied recommendation's price goes to every store its product is linked to that is active at
that moment (EcommercePushService.push_price; the apply fails if one of them does not take it), and
each link keeps when it last took a price (last_price_push_at). The measurement asked one store,
chosen by how the stores are connected when it runs (BUG-618's fix, which stays the rule for a
product none of whose links says it took the price). Fixed 2026-12-21, for a product linked to more
than one store:

  * a store that was not connected when the price was applied never changed its price: once it was
    connected again and had been added first, its sales were taken for the effect of the change;
  * a price pushed to two Shopify stores was measured in the one added first only;
  * when that store's connection failed, the 14- and 30-day windows were read from the other one,
    and compared with the first one's baseline.

And, found by the review of that fix the same day:

  * a store that took the price and no longer has the product (its link turned off since) was
    left out without a word: the outcome was measured in the other stores alone. It is not
    measured now, as when its only store no longer has the product;
  * a shop can be connected twice. When the connection that took the price was disconnected
    since, the outcome waited for it and was marked failed three days after its window, though
    the shop's other connection could be asked (BUG-618's fix asked it). It is asked now.

BUG-1003 (fixed 2026-12-29): the links' push times change after the apply, and the stores with them.
The stores that took the price are stored with the outcome (price_applied_in, the last section here).
Outcomes without them, from before that, are measured by the push times: the tests above that section.

The database, the store and its fixtures are those of tests/test_r3_learning_a_outcome_labels.py.
They are imported from there, so the tests' parameters of the same names are no redefinition.
"""

# ruff: noqa: F811

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import delete

from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.recommendation_outcome import OutcomeLabel
from services.integration.shopify_orders import SalesDataUnavailableError
from services.integration.store_currency import STORE_CURRENCY_SETTING
from tests.test_outcome_measurement_stores import (  # noqa: F401  fixtures and helpers
    DUE,
    FIRST_STORE,
    SECOND_STORE,
    add_store,
    asked,
    first_store,
    sells,
    set_status,
)
from tests.test_r3_learning_a_outcome_labels import (  # noqa: F401  fixtures and helpers
    Sales,
    sessions,
    shop,
    store,
    stored,
)
from workers.tasks import outcome_measurement_tasks as tasks

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]

# A link's last push, seen from the moment the recommendation was marked applied.
AT_THE_APPLY = timedelta(seconds=-20)
NEVER = None

WOO_STORE = "https://woo.example.com"


@pytest.fixture
def links(sessions, shop):
    """links(outcome, (store id, product id in it, last push[, more fields]), ...): the outcome's
    product has these links and no other. The last push is given from the moment the price was applied."""

    async def set_links(outcome_id, *rows) -> None:
        outcome = await stored(sessions, outcome_id)
        async with sessions() as db:
            await db.execute(
                delete(ProductIntegrationLink).where(ProductIntegrationLink.product_id == outcome.product_id)
            )
            for integration_id, external_product_id, pushed, *more in rows:
                shop.applied_at[external_product_id] = outcome.price_applied_at
                db.add(
                    ProductIntegrationLink(
                        product_id=outcome.product_id,
                        integration_id=integration_id,
                        external_product_id=external_product_id,
                        last_price_push_at=None if pushed is None else outcome.price_applied_at + pushed,
                        **(more[0] if more else {}),
                    )
                )
            await db.commit()

    return set_links


# ---------------------------------------------------------------------------
# One of the product's stores took the price
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("first", "second", "asked_for"),
    [
        # Not connected when the price was applied, connected again since.
        (NEVER, AT_THE_APPLY, "second"),
        (AT_THE_APPLY, NEVER, "first"),
        # It took an earlier price, not this one.
        (timedelta(days=-3), AT_THE_APPLY, "second"),
        # A product with many variants: its pushes took 25 minutes.
        (NEVER, timedelta(minutes=-25), "second"),
        # It has taken a later price since.
        (NEVER, timedelta(days=5), "second"),
        # No link says it took this one (both are new since a reconnect): BUG-618's rule, one store.
        (NEVER, NEVER, "first"),
        (timedelta(days=-3), timedelta(days=-3), "first"),
    ],
)
async def test_the_store_that_took_the_price_is_asked(sessions, shop, store, asked, links, first, second, asked_for):
    """Both are connected now, and the first one was added first."""
    outcome_id = await store("first", applied_days_ago=DUE)
    await links(
        outcome_id, (await first_store(sessions), "first", first), (await add_store(sessions), "second", second)
    )
    sells(shop, "first")
    sells(shop, "second")

    assert (await tasks._measure_outcomes("7d"))["measured"] == 1

    assert {product for _, product in asked} == {asked_for}


@pytest.mark.parametrize("status", [IntegrationStatus.ERROR, IntegrationStatus.ACTIVE])
async def test_a_price_only_a_woocommerce_store_took_is_measured_there(sessions, shop, store, asked, links, status):
    """The Shopify store was not connected at the time: its price did not change. Until BUG-933 was fixed
    (2026-12-24) the outcome was marked failed: only Shopify's orders were read."""
    outcome_id = await store("boots", applied_days_ago=DUE)
    shopify = await first_store(sessions)
    woo = await add_store(sessions, WOO_STORE, platform=EcommercePlatform.WOOCOMMERCE)
    await links(outcome_id, (shopify, "boots", NEVER), (woo, "17", AT_THE_APPLY))
    await set_status(sessions, shopify, status)
    sells(shop, "boots")
    sells(shop, "17")

    assert (await tasks._measure_outcomes("7d"))["measured"] == 1

    assert asked == [(WOO_STORE, "17")] * 2
    row = await stored(sessions, outcome_id)
    assert (row.revenue_before, row.revenue_7d_after) == (Decimal("1000.00"), Decimal("1100.00"))
    assert row.outcome_label == OutcomeLabel.POSITIVE


async def test_a_store_that_never_took_the_price_does_not_replace_one_unlinked_since(
    sessions, shop, store, asked, links
):
    """The store that took it no longer has the product: its link is turned off (a products/delete
    webhook, or a sync that no longer finds it)."""
    outcome_id = await store("first", applied_days_ago=DUE)
    first_id, second_id = await first_store(sessions), await add_store(sessions)
    await links(outcome_id, (first_id, "first", AT_THE_APPLY, {"sync_enabled": False}), (second_id, "second", NEVER))
    sells(shop, "first")
    sells(shop, "second")

    assert (await tasks._measure_outcomes("7d"))["failed"] == 1

    assert asked == []


# ---------------------------------------------------------------------------
# Several of them did
# ---------------------------------------------------------------------------


def two_stores_sell(shop) -> None:
    """The week before and after: the first store falls by a tenth, the second, five times its size, rises by a fifth."""
    shop.sales[("first", "before")] = Sales("1000.00", 2000)
    shop.sales[("first", "7d")] = Sales("900.00", 1800)
    shop.sales[("second", "before")] = Sales("5000.00", 10000)
    shop.sales[("second", "7d")] = Sales("6000.00", 12000)


async def test_a_price_pushed_to_two_shopify_stores_is_measured_in_both(sessions, shop, store, asked, links):
    """Before the fix: NEGATIVE, -10%, from the first store alone. The product's sales rose by 15%."""
    outcome_id = await store("first", applied_days_ago=DUE)
    await links(
        outcome_id,
        (await first_store(sessions), "first", AT_THE_APPLY),
        (await add_store(sessions), "second", AT_THE_APPLY),
    )
    two_stores_sell(shop)

    assert (await tasks._measure_outcomes("7d"))["measured"] == 1

    assert sorted(asked) == [(FIRST_STORE, "first")] * 2 + [(SECOND_STORE, "second")] * 2
    row = await stored(sessions, outcome_id)
    assert (row.revenue_before, row.units_sold_before, row.measurement_window_hours) == (Decimal("6000.00"), 12000, 168)
    assert (row.revenue_7d_after, row.units_7d_after, row.revenue_lift_7d) == (Decimal("6900.00"), 13800, 15.0)
    assert (row.outcome_label, row.outcome_score) == (OutcomeLabel.POSITIVE, Decimal("0.15"))


async def test_a_price_pushed_to_a_shopify_and_a_woocommerce_store_is_measured_in_both(
    sessions, shop, store, asked, links
):
    """As in two Shopify stores; until BUG-933 was fixed, in the Shopify store alone."""
    outcome_id = await store("boots", applied_days_ago=DUE)
    woo = await add_store(sessions, WOO_STORE, platform=EcommercePlatform.WOOCOMMERCE)
    await links(outcome_id, (woo, "17", AT_THE_APPLY), (await first_store(sessions), "boots", AT_THE_APPLY))
    sells(shop, "boots")
    sells(shop, "17")

    assert (await tasks._measure_outcomes("7d"))["measured"] == 1

    assert sorted(asked) == [(WOO_STORE, "17")] * 2 + [(FIRST_STORE, "boots")] * 2
    assert (await stored(sessions, outcome_id)).revenue_7d_after == Decimal("2200.00")


@pytest.mark.parametrize(
    ("second_address", "revenue"),
    [
        # One store, its address typed another way.
        ("http://WOO.example.com/", "1100.00"),
        # Two stores: both have a product 17, and it is another one's.
        ("https://other.example.com", "2200.00"),
    ],
)
async def test_a_product_of_one_woocommerce_store_is_counted_once(
    sessions, shop, store, asked, links, second_address, revenue
):
    outcome_id = await store("boots", applied_days_ago=DUE)
    first = await add_store(sessions, WOO_STORE, platform=EcommercePlatform.WOOCOMMERCE)
    second = await add_store(sessions, second_address, platform=EcommercePlatform.WOOCOMMERCE)
    await links(outcome_id, (first, "17", AT_THE_APPLY), (second, "17", AT_THE_APPLY))
    sells(shop, "17")

    assert (await tasks._measure_outcomes("7d"))["measured"] == 1

    assert (await stored(sessions, outcome_id)).revenue_7d_after == Decimal(revenue)


@pytest.mark.parametrize(("second_currency", "measured"), [("USD", 1), (None, 1), ("EUR", 0)])
async def test_amounts_in_two_currencies_are_not_added_up(
    sessions, shop, store, asked, links, second_currency, measured
):
    outcome_id = await store("first", applied_days_ago=DUE)
    first_id, second_id = await first_store(sessions), await add_store(sessions)
    async with sessions() as db:
        for integration_id, currency in ((first_id, "USD"), (second_id, second_currency)):
            (await db.get(Integration, integration_id)).settings = {STORE_CURRENCY_SETTING: currency}
        await db.commit()
    await links(outcome_id, (first_id, "first", AT_THE_APPLY), (second_id, "second", AT_THE_APPLY))
    two_stores_sell(shop)

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"]) == (measured, 1 - measured)
    assert bool(asked) == bool(measured)


@pytest.mark.parametrize(
    ("noted", "before", "after", "measured"),
    [
        ("USD", "USD", "USD", 1),
        ("USD", None, "USD", 1),  # nothing sold in the week before
        ("USD", "EUR", "EUR", 0),  # a plugin sells in the customer's currency
        (None, "EUR", "EUR", 1),
        (None, "USD", "EUR", 0),  # the two weeks cannot be compared
    ],
)
async def test_woocommerce_orders_in_another_currency_are_not_measured(
    sessions, shop, store, links, noted, before, after, measured
):
    outcome_id = await store("boots", applied_days_ago=DUE)
    woo = await add_store(sessions, WOO_STORE, platform=EcommercePlatform.WOOCOMMERCE)
    async with sessions() as db:
        (await db.get(Integration, woo)).settings = {STORE_CURRENCY_SETTING: noted}
        await db.commit()
    await links(outcome_id, (woo, "17", AT_THE_APPLY))
    shop.sales[("17", "before")] = Sales("1000.00", 20, before)
    shop.sales[("17", "7d")] = Sales("1100.00", 22, after)

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"]) == (measured, 1 - measured)


@pytest.mark.parametrize(
    ("first_status", "asked_store"),
    [
        (IntegrationStatus.ACTIVE, FIRST_STORE),
        (IntegrationStatus.ERROR, f"https://{FIRST_STORE}"),
        (IntegrationStatus.DISCONNECTED, f"https://{FIRST_STORE}"),
    ],
)
async def test_a_product_of_one_shop_is_counted_once(sessions, shop, store, asked, links, first_status, asked_store):
    """It has a link per variant, and an account can have the same shop connected twice (its address
    typed another way: services/integration/token_manager.py). Its id in the shop is the same, and
    the connection that works is used: both took the price, so an ACTIVE one before one in ERROR."""
    outcome_id = await store("boots", applied_days_ago=DUE)
    first_id = await first_store(sessions)
    again = await add_store(sessions, f"https://{FIRST_STORE}")
    await links(
        outcome_id,
        (first_id, "boots", AT_THE_APPLY, {"external_variant_id": "41"}),
        (first_id, "boots", AT_THE_APPLY, {"external_variant_id": "42"}),
        (again, "boots", AT_THE_APPLY, {"external_variant_id": "41"}),
    )
    await set_status(sessions, first_id, first_status)
    sells(shop, "boots")

    assert (await tasks._measure_outcomes("7d"))["measured"] == 1

    assert asked == [(asked_store, "boots")] * 2
    assert (await stored(sessions, outcome_id)).revenue_7d_after == Decimal("1100.00")


@pytest.mark.parametrize("period", ["before", "7d"])
async def test_the_outcome_waits_for_the_one_that_cannot_answer_now(sessions, shop, store, asked, links, period):
    """The total of one of its stores is not the product's. The other store's own products are not held up."""
    in_both = await store("first", applied_days_ago=DUE + 0.3)
    in_first = await store("boots", applied_days_ago=DUE + 0.2)
    in_second = await store("sandals", applied_days_ago=DUE + 0.1)
    first_id, second_id = await first_store(sessions), await add_store(sessions)
    await links(in_both, (first_id, "first", AT_THE_APPLY), (second_id, "second", AT_THE_APPLY))
    await links(in_second, (second_id, "sandals", AT_THE_APPLY))
    two_stores_sell(shop)
    sells(shop, "boots")
    sells(shop, "sandals")
    shop.sales[("second", period)] = SalesDataUnavailableError(SalesDataUnavailableError.SHOPIFY_ERROR)

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (1, 0, 2)
    assert "sandals" not in {product for _, product in asked}
    assert (await stored(sessions, in_first)).measurement_status == "measured_7d"
    for outcome_id in (in_both, in_second):
        row = await stored(sessions, outcome_id)
        assert (row.measurement_status, row.revenue_before) == ("decision_recorded", Decimal("0"))

    # The next run, the store answering again.
    two_stores_sell(shop)
    assert (await tasks._measure_outcomes("7d"))["measured"] == 2
    assert (await stored(sessions, in_both)).revenue_7d_after == Decimal("6900.00")


async def test_a_store_that_could_not_answer_holds_up_the_products_it_shares(sessions, shop, store, asked, links):
    """It could not answer for an earlier outcome of the run: an outcome of a product in it and in
    another store waits as well, and neither store is asked for it."""
    alone = await store("sandals", applied_days_ago=DUE + 0.2)
    in_both = await store("first", applied_days_ago=DUE + 0.1)
    first_id, second_id = await first_store(sessions), await add_store(sessions)
    await links(alone, (second_id, "sandals", AT_THE_APPLY))
    await links(in_both, (first_id, "first", AT_THE_APPLY), (second_id, "second", AT_THE_APPLY))
    two_stores_sell(shop)
    shop.sales[("sandals", "before")] = SalesDataUnavailableError(SalesDataUnavailableError.SHOPIFY_ERROR)

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (0, 0, 2)
    assert asked == [(SECOND_STORE, "sandals")]
    assert (await stored(sessions, in_both)).measurement_status == "decision_recorded"


@pytest.mark.parametrize(
    ("took_it", "its_status", "other_status", "asked_store"),
    [
        # The connection that took the price is not connected now, and the same shop is connected
        # again under another row, whose link has taken no price yet: that one is asked.
        ("first", IntegrationStatus.DISCONNECTED, IntegrationStatus.ACTIVE, f"https://{FIRST_STORE}"),
        ("first", IntegrationStatus.PAUSED, IntegrationStatus.ACTIVE, f"https://{FIRST_STORE}"),
        # One in ERROR can be asked (its token may well work), a disconnected one cannot.
        ("first", IntegrationStatus.DISCONNECTED, IntegrationStatus.ERROR, f"https://{FIRST_STORE}"),
        # An ACTIVE connection before one in ERROR, as for the product's stores (BUG-618's rule).
        ("first", IntegrationStatus.ERROR, IntegrationStatus.ACTIVE, f"https://{FIRST_STORE}"),
        # Of two ACTIVE ones, the one that took the price, though the other was added first.
        ("again", IntegrationStatus.ACTIVE, IntegrationStatus.ACTIVE, f"https://{FIRST_STORE}"),
    ],
)
async def test_another_connection_of_the_same_shop_stands_in_for_the_one_that_took_the_price(
    sessions, shop, store, asked, links, took_it, its_status, other_status, asked_store
):
    """An account can have one shop connected twice (its address typed another way): the product's
    id is the same in both. Before the fix, an outcome whose connection was disconnected since
    waited for it, and was marked failed three days after its window (BUG-618's fix measured it
    through the shop's working connection)."""
    outcome_id = await store("boots", applied_days_ago=DUE)
    first_id = await first_store(sessions)
    again = await add_store(sessions, f"https://{FIRST_STORE}")
    taker, other = (first_id, again) if took_it == "first" else (again, first_id)
    await links(outcome_id, (taker, "boots", AT_THE_APPLY), (other, "boots", NEVER))
    await set_status(sessions, taker, its_status)
    await set_status(sessions, other, other_status)
    sells(shop, "boots")

    assert (await tasks._measure_outcomes("7d"))["measured"] == 1

    assert asked == [(asked_store, "boots")] * 2
    assert (await stored(sessions, outcome_id)).revenue_7d_after == Decimal("1100.00")


async def test_a_connection_whose_link_is_turned_off_does_not_stand_in(sessions, shop, store, asked, links):
    """The shop's other connection no longer has the product either: the outcome waits for the
    connection that took the price, as for a store of its own."""
    outcome_id = await store("boots", applied_days_ago=DUE)
    first_id = await first_store(sessions)
    again = await add_store(sessions, f"https://{FIRST_STORE}")
    await links(outcome_id, (first_id, "boots", AT_THE_APPLY), (again, "boots", NEVER, {"sync_enabled": False}))
    await set_status(sessions, first_id, IntegrationStatus.DISCONNECTED)
    sells(shop, "boots")

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (0, 0, 1)
    assert asked == []


async def test_the_shops_other_connection_does_not_stand_in_for_a_product_removed_from_it(
    sessions, shop, store, asked, links
):
    """The link that took the price was turned off since (the product was deleted from the shop, or
    a sync no longer found it); the shop's other connection, which no sync has updated, still has
    its link. As for a store of its own, the outcome is not measured."""
    outcome_id = await store("boots", applied_days_ago=DUE)
    first_id = await first_store(sessions)
    again = await add_store(sessions, f"https://{FIRST_STORE}")
    await links(outcome_id, (first_id, "boots", AT_THE_APPLY, {"sync_enabled": False}), (again, "boots", NEVER))
    sells(shop, "boots")

    assert (await tasks._measure_outcomes("7d"))["failed"] == 1

    assert asked == []


@pytest.mark.parametrize("status", [IntegrationStatus.PAUSED, IntegrationStatus.DISCONNECTED])
async def test_an_outcome_is_not_measured_in_part_of_its_stores(sessions, shop, store, asked, links, status):
    """One of them was disconnected after it took the price: the outcome waits for it, as it does for
    its only store (BUG-618). The other store's sales alone would be another product's outcome."""
    outcome_id = await store("first", applied_days_ago=DUE)
    first_id, second_id = await first_store(sessions), await add_store(sessions)
    await links(outcome_id, (first_id, "first", AT_THE_APPLY), (second_id, "second", AT_THE_APPLY))
    await set_status(sessions, second_id, status)
    two_stores_sell(shop)

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (0, 0, 1)
    row = await stored(sessions, outcome_id)
    assert (row.measurement_status, row.revenue_before) == ("decision_recorded", Decimal("0"))

    await set_status(sessions, second_id, IntegrationStatus.ACTIVE)
    assert (await tasks._measure_outcomes("7d"))["measured"] == 1
    assert (await stored(sessions, outcome_id)).revenue_7d_after == Decimal("6900.00")


async def test_an_outcome_is_not_measured_without_a_store_that_no_longer_has_its_product(
    sessions, shop, store, asked, links
):
    """Both stores took the price, and the second one's link was turned off since (the product was
    deleted there, or a sync no longer found it): its sales there cannot be read. Before the fix the
    outcome was measured in the first store alone: NEGATIVE, -10%, where the product's sales rose
    by 15% (6000.00 to 6900.00)."""
    outcome_id = await store("first", applied_days_ago=DUE)
    await links(
        outcome_id,
        (await first_store(sessions), "first", AT_THE_APPLY),
        (await add_store(sessions), "second", AT_THE_APPLY, {"sync_enabled": False}),
    )
    two_stores_sell(shop)

    result = await tasks._measure_outcomes("7d")

    assert (result["measured"], result["failed"], result["skipped"]) == (0, 1, 0)
    assert asked == []
    row = await stored(sessions, outcome_id)
    assert (row.measurement_status, row.revenue_before, row.revenue_7d_after) == (
        "measurement_failed",
        Decimal("0"),
        None,
    )
    assert (row.outcome_label, row.outcome_score) == (OutcomeLabel.INCONCLUSIVE, Decimal("0"))


async def test_a_product_is_still_in_a_store_while_one_of_its_variants_is(sessions, shop, store, asked, links):
    """The second store has a link per variant, and one variant was deleted there: the product is
    still linked, and measured in both stores."""
    outcome_id = await store("first", applied_days_ago=DUE)
    second_id = await add_store(sessions)
    await links(
        outcome_id,
        (await first_store(sessions), "first", AT_THE_APPLY),
        (second_id, "second", AT_THE_APPLY, {"external_variant_id": "41", "sync_enabled": False}),
        (second_id, "second", AT_THE_APPLY, {"external_variant_id": "42"}),
    )
    two_stores_sell(shop)

    assert (await tasks._measure_outcomes("7d"))["measured"] == 1

    assert sorted(asked) == [(FIRST_STORE, "first")] * 2 + [(SECOND_STORE, "second")] * 2
    assert (await stored(sessions, outcome_id)).revenue_7d_after == Decimal("6900.00")


# ---------------------------------------------------------------------------
# The later windows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [IntegrationStatus.ERROR, IntegrationStatus.DISCONNECTED])
async def test_every_window_is_read_from_the_stores_of_the_baseline(sessions, shop, store, asked, links, status):
    """The 7-day run read 6000.00 a week from both. Since then a sync of the second store failed
    (ERROR: its token still works), or it was disconnected. Compared with that baseline, the first
    store's 14 days alone (1800.00) read as a fall of 85%."""
    outcome_id = await store(
        "first",
        applied_days_ago=15,
        measurement_status="measured_7d",
        measurement_window_hours=168,
        revenue_before=Decimal("6000.00"),
        units_sold_before=120,
        outcome_label=OutcomeLabel.POSITIVE,
        outcome_score=Decimal("0.15"),
    )
    first_id, second_id = await first_store(sessions), await add_store(sessions)
    await links(outcome_id, (first_id, "first", AT_THE_APPLY), (second_id, "second", AT_THE_APPLY))
    await set_status(sessions, second_id, status)
    shop.sales[("first", "14d")] = Sales("1800.00", 36)
    shop.sales[("second", "14d")] = Sales("12000.00", 240)

    result = await tasks._measure_outcomes("14d")

    row = await stored(sessions, outcome_id)
    if status == IntegrationStatus.ERROR:
        assert result["measured"] == 1
        assert (row.revenue_14d_after, row.units_14d_after, row.revenue_lift_14d) == (Decimal("13800.00"), 276, 15.0)
    else:
        assert result["skipped"] == 1
        assert (row.measurement_status, row.revenue_14d_after, row.revenue_lift_14d) == ("measured_7d", None, None)
    # The 7-day figures and the label stay as they were (the learning jobs compare the two).
    assert (row.revenue_before, row.units_sold_before, row.measurement_window_hours) == (Decimal("6000.00"), 120, 168)
    assert (row.outcome_label, row.outcome_score) == (OutcomeLabel.POSITIVE, Decimal("0.15"))


async def test_a_later_window_is_not_read_without_a_store_of_the_baseline(sessions, shop, store, asked, links):
    """The 7-day run read 6000.00 a week from both stores. The second one's link was turned off
    since: the first store's 14 days alone (1800.00) read as a fall of 85% against that baseline.
    Before the fix they were recorded; now the 14-day window is not measured."""
    outcome_id = await store(
        "first",
        applied_days_ago=15,
        measurement_status="measured_7d",
        measurement_window_hours=168,
        revenue_before=Decimal("6000.00"),
        units_sold_before=120,
        revenue_7d_after=Decimal("6900.00"),
        outcome_label=OutcomeLabel.POSITIVE,
        outcome_score=Decimal("0.15"),
    )
    await links(
        outcome_id,
        (await first_store(sessions), "first", AT_THE_APPLY),
        (await add_store(sessions), "second", AT_THE_APPLY, {"sync_enabled": False}),
    )
    shop.sales[("first", "14d")] = Sales("1800.00", 36)

    result = await tasks._measure_outcomes("14d")

    assert (result["measured"], result["failed"]) == (0, 1)
    assert asked == []
    row = await stored(sessions, outcome_id)
    assert (row.measurement_status, row.revenue_14d_after, row.revenue_lift_14d) == ("measurement_failed", None, None)
    # The 7-day figures and the label stay as they were.
    assert (row.revenue_before, row.revenue_7d_after) == (Decimal("6000.00"), Decimal("6900.00"))
    assert (row.outcome_label, row.outcome_score) == (OutcomeLabel.POSITIVE, Decimal("0.15"))


# ---------------------------------------------------------------------------
# The stores that took the price are stored with the outcome (BUG-1003)
# ---------------------------------------------------------------------------


def applied_in(**stores) -> dict:
    """price_applied_in of a price that the product took under these ids: product id in the store -> store id."""
    return {str(integration_id): [product] for product, integration_id in stores.items()}


async def measured_after_7_days(store, weekly: str, **stores):
    """An outcome of `stores` whose product sold for `weekly` in the week before its price and in the one after."""
    return await store(
        "first",
        applied_days_ago=15,
        measurement_status="measured_7d",
        measurement_window_hours=168,
        revenue_before=Decimal(weekly),
        units_sold_before=20,
        revenue_7d_after=Decimal(weekly),
        price_applied_in=applied_in(**stores),
    )


async def test_a_store_that_took_only_a_later_price_does_not_count(sessions, shop, store, asked, links):
    """It was paused when the price was applied, and took the next one. Before the fix it counted from then
    on: 0% after 7 days, from one store, and +100% after 14, from two."""
    first_id, second_id = await first_store(sessions), await add_store(sessions)
    outcome_id = await measured_after_7_days(store, "1000.00", first=first_id)
    await links(outcome_id, (first_id, "first", AT_THE_APPLY), (second_id, "second", timedelta(days=10)))
    shop.sales[("first", "14d")] = Sales("2000.00", 40)
    shop.sales[("second", "14d")] = Sales("2000.00", 40)

    assert (await tasks._measure_outcomes("14d"))["measured"] == 1

    assert asked == [(FIRST_STORE, "first")]
    row = await stored(sessions, outcome_id)
    assert (row.revenue_14d_after, row.revenue_lift_14d) == (Decimal("2000.00"), 0.0)


async def test_nor_does_one_that_took_only_the_price_before(sessions, shop, store, asked, links):
    """Five minutes before the apply: by its link's push time it could be this price (APPLY_CLAIM_LEASE)."""
    first_id, second_id = await first_store(sessions), await add_store(sessions)
    outcome_id = await store("first", applied_days_ago=DUE, price_applied_in=applied_in(first=first_id))
    await links(outcome_id, (first_id, "first", AT_THE_APPLY), (second_id, "second", timedelta(minutes=-5)))
    two_stores_sell(shop)

    assert (await tasks._measure_outcomes("7d"))["measured"] == 1

    assert asked == [(FIRST_STORE, "first")] * 2
    assert (await stored(sessions, outcome_id)).revenue_lift_7d == -10.0


@pytest.mark.parametrize(
    "link_now",
    [
        pytest.param(None, id="the store was deleted from the app"),
        pytest.param(("second-again", NEVER), id="the product was deleted there and pushed again"),
        pytest.param(("second-again", timedelta(days=10)), id="and has taken a later price since"),
    ],
)
async def test_an_outcome_is_not_measured_without_a_store_its_price_was_applied_in(
    sessions, shop, store, asked, links, link_now
):
    """Before the fix the 14 days were those of the first store alone: -50%. The product that was pushed
    again is a new one in the store, and the orders of the deleted one no longer name it."""
    first_id, second_id = await first_store(sessions), await add_store(sessions)
    outcome_id = await measured_after_7_days(store, "2000.00", first=first_id, second=second_id)
    await links(outcome_id, (first_id, "first", AT_THE_APPLY), *([(second_id, *link_now)] if link_now else []))
    if link_now is None:
        async with sessions() as db:
            await db.execute(delete(Integration).where(Integration.id == second_id))
            await db.commit()
    shop.sales[("first", "14d")] = Sales("2000.00", 40)
    shop.sales[("second-again", "14d")] = Sales("100.00", 2)

    result = await tasks._measure_outcomes("14d")

    assert (result["measured"], result["failed"], asked) == (0, 1, [])
    row = await stored(sessions, outcome_id)
    assert (row.measurement_status, row.revenue_14d_after, row.revenue_lift_14d) == ("measurement_failed", None, None)
    assert (row.revenue_before, row.revenue_7d_after) == (Decimal("2000.00"), Decimal("2000.00"))


async def test_nor_without_one_whose_data_shopify_had_us_erase(sessions, shop, store, asked, links):
    """shop/redact took its connection, its link and the product's ids there: only our id of it is left."""
    first_id = await first_store(sessions)
    stores = applied_in(first=first_id) | {str(uuid4()): []}
    outcome_id = await store("first", applied_days_ago=DUE, price_applied_in=stores)
    await links(outcome_id, (first_id, "first", AT_THE_APPLY))
    sells(shop, "first")

    assert (await tasks._measure_outcomes("7d"))["failed"] == 1

    assert asked == []


async def test_a_store_its_price_was_applied_in_is_waited_for(sessions, shop, store, asked, links):
    """Disconnected since, as above without the stored stores. Its link has no push time (BUG-930: a write
    that failed after the push), so the first store was measured alone before the fix."""
    first_id, second_id = await first_store(sessions), await add_store(sessions)
    stores = applied_in(first=first_id, second=second_id)
    outcome_id = await store("first", applied_days_ago=DUE, price_applied_in=stores)
    await links(outcome_id, (first_id, "first", AT_THE_APPLY), (second_id, "second", NEVER))
    await set_status(sessions, second_id, IntegrationStatus.DISCONNECTED)
    two_stores_sell(shop)

    assert (await tasks._measure_outcomes("7d"))["skipped"] == 1

    assert (await stored(sessions, outcome_id)).measurement_status == "decision_recorded"
    await set_status(sessions, second_id, IntegrationStatus.ACTIVE)
    assert (await tasks._measure_outcomes("7d"))["measured"] == 1
    assert (await stored(sessions, outcome_id)).revenue_7d_after == Decimal("6900.00")


async def test_a_shopify_store_deleted_and_connected_again_is_the_same_store(sessions, shop, store, asked, links):
    """The app gives it a new id, and the product's id in it is Shopify's: no other store has one like it."""
    first_id, again = await first_store(sessions), await add_store(sessions)
    stores = applied_in(first=first_id, second=uuid4())
    outcome_id = await store("first", applied_days_ago=DUE, price_applied_in=stores)
    await links(outcome_id, (first_id, "first", AT_THE_APPLY), (again, "second", NEVER))
    two_stores_sell(shop)

    assert (await tasks._measure_outcomes("7d"))["measured"] == 1

    assert sorted(set(asked)) == [(FIRST_STORE, "first"), (SECOND_STORE, "second")]
    assert (await stored(sessions, outcome_id)).revenue_7d_after == Decimal("6900.00")


async def test_a_woocommerce_store_is_not_taken_for_a_deleted_one(sessions, shop, store, asked, links):
    """Every WooCommerce store counts its products from 1: product 17 of another store is another product."""
    outcome_id = await store("17", applied_days_ago=DUE, price_applied_in=applied_in(**{"17": uuid4()}))
    woo = await add_store(sessions, WOO_STORE, platform=EcommercePlatform.WOOCOMMERCE)
    await links(outcome_id, (woo, "17", NEVER))
    sells(shop, "17")

    assert (await tasks._measure_outcomes("7d"))["failed"] == 1

    assert asked == []
