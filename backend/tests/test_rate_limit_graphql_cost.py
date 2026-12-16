"""
services/integration/rate_limit.py: the GraphQL Admin API's cost bucket slows a store down
(BUG-472).

Shopify's GraphQL Admin API limits by query cost. Every answer reports the app's bucket for
the store in its body, extensions.cost.throttleStatus {maximumAvailable, currentlyAvailable,
restoreRate}, and a request the bucket cannot pay for is refused as a THROTTLED GraphQL
error (HTTP 200). The tracker only read the REST Admin API's call-limit header, which these
answers never carry, so nothing slowed a store down before Shopify refused its requests.

graphql_cost_wait_seconds() says how long the next request should wait; the state and the
tracker keep that as the store's rate limit, which wait_if_needed() (RetryableClient, before
every request) then sleeps.

Time is a clock the tests move (rate_limit.datetime is replaced); asyncio.sleep is mocked.
New names are looked up on the module inside the tests.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from services.integration import rate_limit as rate_limit_module
from services.integration.rate_limit import RateLimitState, RateLimitTracker

STORE = "my-store.myshopify.com"
OTHER_STORE = "other-store.myshopify.com"
START = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
SLEEP = "services.integration.rate_limit.asyncio.sleep"


def cost(available, *, requested=1, bucket=2000.0, restore=100.0) -> dict:
    """An answer's extensions.cost (a Standard plan's bucket unless told otherwise)."""
    return {
        "requestedQueryCost": requested,
        "actualQueryCost": requested,
        "throttleStatus": {"maximumAvailable": bucket, "currentlyAvailable": available, "restoreRate": restore},
    }


def wait_for(cost_value, *, throttled=False, **refused) -> float:
    """graphql_cost_wait_seconds; `refused` passes max_cost_exceeded on when a test gives it."""
    return rate_limit_module.graphql_cost_wait_seconds(cost_value, throttled=throttled, **refused)


class _Clock:
    """Stands in for the datetime class rate_limit.py uses: now() is what the test says."""

    def __init__(self):
        self.current = START

    def now(self, tz=None):
        assert tz is UTC
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    c = _Clock()
    monkeypatch.setattr(rate_limit_module, "datetime", c)
    return c


@pytest.fixture
def backoff():
    return rate_limit_module.DEFAULT_BACKOFF_SECONDS


@pytest.fixture
def cap():
    return rate_limit_module.MAX_WAIT_SECONDS


# ──────────────────────────────────────────────
# How long: graphql_cost_wait_seconds
# ──────────────────────────────────────────────


class TestHowLongTheNextRequestWaits:
    def test_shopifys_documented_answer_asks_for_no_wait(self):
        """The example of Shopify's rate-limit page: 1954 of 2000 points left after a 101-point query."""
        documented = {
            "requestedQueryCost": 101,
            "actualQueryCost": 46,
            "throttleStatus": {"maximumAvailable": 2000, "currentlyAvailable": 1954, "restoreRate": 100},
        }

        assert wait_for(documented) == 0.0

    def test_a_full_bucket_asks_for_no_wait(self):
        assert wait_for(cost(1997, requested=3)) == 0.0

    def test_room_for_another_request_like_this_one_asks_for_no_wait(self):
        assert wait_for(cost(150, requested=102)) == 0.0

    def test_fewer_points_than_the_request_just_made_waits_for_the_gap(self):
        """50 points left, the query costs 102: 52 points at 100 a second."""
        assert wait_for(cost(50, requested=102)) == pytest.approx(0.52)

    def test_less_than_the_reserve_waits_even_for_cheap_requests(self):
        """40 of 2000 points (under 5%) left after a 1-point query: back up to 100 points."""
        assert wait_for(cost(40, requested=1)) == pytest.approx(0.6)

    def test_an_empty_bucket(self):
        assert wait_for(cost(0, requested=1)) == pytest.approx(1.0)

    @pytest.mark.parametrize(
        ("bucket", "restore", "available", "requested", "expected"),
        [
            pytest.param(2000.0, 100.0, 300, 1000, 7.0, id="standard-request-cost"),
            pytest.param(4000.0, 200.0, 100, 10, 0.5, id="advanced-reserve"),
            pytest.param(20000.0, 1000.0, 500, 50, 0.5, id="plus-reserve"),
            # A single query costs at most 1000 points: on this plan the reserve (2000) is the mark.
            pytest.param(40000.0, 2000.0, 100, 1000, 0.95, id="enterprise-reserve"),
            pytest.param(1000.0, 50.0, 92, 752, 13.2, id="older-50-a-second-bucket"),
        ],
    )
    def test_every_plan(self, bucket, restore, available, requested, expected):
        assert wait_for(cost(available, requested=requested, bucket=bucket, restore=restore)) == pytest.approx(expected)

    def test_the_wait_is_capped(self, cap):
        """1000 points missing at 1 point a second would be 1000 s: no wait is longer than the cap."""
        assert wait_for(cost(0, requested=1000, restore=1.0)) == cap
        assert wait_for(cost(0, requested=1000, restore=1.0), throttled=True) == cap
        assert wait_for(cost(0, requested=1000, restore=5e-324)) == cap  # a division that overflows

    def test_a_throttled_request_waits_until_the_bucket_can_pay_for_it(self):
        """Throttled at 92 points for a 752-point query, 50 points a second: 13.2 s."""
        assert wait_for(cost(92, requested=752, bucket=1000.0, restore=50.0), throttled=True) == pytest.approx(13.2)

    def test_a_throttled_request_whose_cost_shows_no_gap_waits_the_default_backoff(self, backoff):
        assert wait_for(cost(1990, requested=10), throttled=True) == backoff

    @pytest.mark.parametrize(
        ("available", "requested"),
        [
            pytest.param(2000, 2003, id="shopifys-example-full-bucket"),
            pytest.param(1500, 2003, id="shopifys-example"),
            pytest.param(300, 1001, id="just-over-the-limit"),
            pytest.param(0, 5003, id="far-over-the-limit"),
        ],
    )
    def test_a_request_over_the_single_query_limit_sets_no_mark(self, available, requested):
        """
        Shopify refuses a query that asks for more than 1,000 points before it runs it, whatever
        the bucket holds (MAX_COST_EXCEEDED): no wait helps it, and the next request is another
        one. Only the reserve counts: 100 of 2000 points.
        """
        expected = max(100 - available, 0) / 100.0
        assert wait_for(cost(available, requested=requested)) == pytest.approx(expected)

    def test_a_request_of_the_single_query_limit_still_sets_the_mark(self):
        assert wait_for(cost(300, requested=1000)) == pytest.approx(7.0)

    def test_a_request_refused_for_its_cost_sets_no_mark_whatever_the_figure(self):
        """
        BUG-472 follow-up: MAX_COST_EXCEEDED (ShopifyService._graphql passes it on as
        max_cost_exceeded) says Shopify refused the query for its requested cost, before running
        it: that cost sets no mark, whatever the figure, under the 1,000 points this code knows
        as the limit too. The reserve still counts: 100 of 2000 points.
        """
        assert wait_for(cost(500, requested=900)) == pytest.approx(4.0)  # the cost of a query that ran
        assert wait_for(cost(500, requested=900), max_cost_exceeded=True) == 0.0
        assert wait_for(cost(40, requested=900), max_cost_exceeded=True) == pytest.approx(0.6)
        assert wait_for(cost(1500, requested=2003), max_cost_exceeded=True) == 0.0

    def test_a_request_larger_than_the_bucket_sets_no_mark(self, backoff):
        """A bucket of 500 points (no plan has one this small) can never pay 800: only the reserve counts."""
        assert wait_for(cost(400, requested=800, bucket=500.0, restore=50.0)) == 0.0
        assert wait_for(cost(10, requested=800, bucket=500.0, restore=50.0)) == pytest.approx(0.3)
        assert wait_for(cost(400, requested=800, bucket=500.0, restore=50.0), throttled=True) == backoff

    def test_an_unreadable_request_cost_still_leaves_the_reserve(self):
        unreadable = cost(40)
        unreadable["requestedQueryCost"] = "lots"
        assert wait_for(unreadable) == pytest.approx(0.6)

    def test_an_unreadable_bucket_size_still_leaves_the_request_cost(self):
        unreadable = cost(50, requested=102)
        unreadable["throttleStatus"]["maximumAvailable"] = None
        assert wait_for(unreadable) == pytest.approx(0.52)

    @pytest.mark.parametrize(
        "unreadable",
        [
            pytest.param(None, id="no-cost"),
            pytest.param("cost", id="text"),
            pytest.param([1, 2, 3], id="list"),
            pytest.param({}, id="empty"),
            pytest.param({"requestedQueryCost": 5}, id="no-throttle-status"),
            pytest.param({"throttleStatus": None}, id="null-throttle-status"),
            pytest.param({"throttleStatus": [0, 100]}, id="list-throttle-status"),
            pytest.param({"throttleStatus": {"maximumAvailable": 2000, "restoreRate": 100}}, id="no-available"),
            pytest.param({"throttleStatus": {"currentlyAvailable": 0, "maximumAvailable": 2000}}, id="no-restore"),
            pytest.param(cost("0"), id="available-text"),
            pytest.param(cost(True), id="available-bool"),
            pytest.param(cost(-5), id="available-negative"),
            pytest.param(cost(float("nan")), id="available-nan"),
            pytest.param(cost(float("-inf")), id="available-minus-infinity"),
            pytest.param(cost(10**400), id="available-too-large-for-a-float"),
            pytest.param(cost(0, restore=0), id="restore-zero"),
            pytest.param(cost(0, restore=-100), id="restore-negative"),
            pytest.param(cost(0, restore="100"), id="restore-text"),
            pytest.param(cost(0, restore=True), id="restore-bool"),
            pytest.param(cost(0, restore=float("inf")), id="restore-infinite"),
        ],
    )
    def test_a_cost_that_cannot_be_read_asks_for_no_wait_unless_throttled(self, unreadable, backoff):
        assert wait_for(unreadable) == 0.0
        assert wait_for(unreadable, throttled=True) == backoff


# ──────────────────────────────────────────────
# The state: RateLimitState.update_from_graphql_cost
# ──────────────────────────────────────────────


class TestTheStoreState:
    def test_a_nearly_empty_bucket_limits_the_store_until_it_has_refilled(self, clock):
        s = RateLimitState()

        wait = s.update_from_graphql_cost(cost(50, requested=102))

        assert wait == pytest.approx(0.52)
        assert s.is_limited is True
        assert s.reset_at == START + timedelta(seconds=0.52)
        assert s.last_request_at == START
        assert s.should_wait() is True
        assert s.get_wait_time() == pytest.approx(0.52)
        clock.advance(0.53)
        assert s.should_wait() is False
        assert s.get_wait_time() == 0.0

    def test_a_bucket_with_room_changes_nothing(self, clock):
        s = RateLimitState()

        assert s.update_from_graphql_cost(cost(1997, requested=3)) == 0.0

        assert (s.is_limited, s.reset_at, s.remaining, s.limit) == (False, None, None, None)
        assert s.last_request_at == START
        assert s.should_wait() is False

    def test_a_bucket_with_room_does_not_end_a_limit_set_by_a_429(self, clock):
        s = RateLimitState()
        s.mark_rate_limited(10.0)

        s.update_from_graphql_cost(cost(1997, requested=3))

        assert s.is_limited is True
        assert s.reset_at == START + timedelta(seconds=10)

    def test_a_later_end_already_known_stays(self, clock):
        s = RateLimitState()
        s.mark_rate_limited(10.0)

        assert s.update_from_graphql_cost(cost(50, requested=102)) == pytest.approx(0.52)

        assert s.reset_at == START + timedelta(seconds=10)

    def test_an_earlier_end_is_pushed_back(self, clock):
        s = RateLimitState()
        s.update_from_graphql_cost(cost(90, requested=100))  # 0.1 s

        s.update_from_graphql_cost(cost(0, requested=100))  # 1 s

        assert s.reset_at == START + timedelta(seconds=1)

    def test_throttled_limits_the_store_for_the_time_the_request_needs(self, clock):
        s = RateLimitState()

        wait = s.update_from_graphql_cost(cost(92, requested=752, bucket=1000.0, restore=50.0), throttled=True)

        assert wait == pytest.approx(13.2)
        assert s.is_limited is True
        assert s.reset_at == START + timedelta(seconds=13.2)

    def test_throttled_without_a_cost_limits_the_store_for_the_default_backoff(self, clock, backoff):
        s = RateLimitState()

        assert s.update_from_graphql_cost(None, throttled=True) == backoff

        assert s.reset_at == START + timedelta(seconds=backoff)
        clock.advance(backoff + 0.01)
        assert s.should_wait() is False

    def test_a_request_refused_for_its_cost_does_not_limit_the_store(self, clock):
        s = RateLimitState()

        assert s.update_from_graphql_cost(cost(500, requested=900), max_cost_exceeded=True) == 0.0

        assert (s.is_limited, s.reset_at) == (False, None)
        assert s.last_request_at == START


# ──────────────────────────────────────────────
# The tracker: the store's next request waits
# ──────────────────────────────────────────────


class TestTheNextRequestWaits:
    async def test_the_next_request_to_the_store_waits_for_the_bucket(self, clock):
        t = RateLimitTracker()

        assert await t.update_from_graphql_cost(STORE, cost(50, requested=102)) == pytest.approx(0.52)

        with patch(SLEEP, new_callable=AsyncMock) as sleep:
            waited = await t.wait_if_needed(STORE)
        assert waited == pytest.approx(0.52)
        sleep.assert_awaited_once()
        assert sleep.await_args.args[0] == pytest.approx(0.52)

    async def test_after_throttled_the_next_request_waits_the_computed_time(self, clock):
        t = RateLimitTracker()

        await t.update_from_graphql_cost(STORE, cost(92, requested=752, bucket=1000.0, restore=50.0), throttled=True)

        with patch(SLEEP, new_callable=AsyncMock) as sleep:
            await t.wait_if_needed(STORE)
        assert sleep.await_args.args[0] == pytest.approx(13.2)

    async def test_a_bucket_with_room_makes_no_request_wait(self, clock):
        t = RateLimitTracker()

        assert await t.update_from_graphql_cost(STORE, cost(1997, requested=3)) == 0.0

        with patch(SLEEP, new_callable=AsyncMock) as sleep:
            assert await t.wait_if_needed(STORE) == 0.0
        sleep.assert_not_awaited()

    async def test_a_request_refused_for_its_cost_makes_no_request_wait(self, clock):
        t = RateLimitTracker()

        assert await t.update_from_graphql_cost(STORE, cost(500, requested=900), max_cost_exceeded=True) == 0.0

        with patch(SLEEP, new_callable=AsyncMock) as sleep:
            assert await t.wait_if_needed(STORE) == 0.0
        sleep.assert_not_awaited()

    async def test_each_store_has_its_own_bucket(self, clock):
        t = RateLimitTracker()

        await t.update_from_graphql_cost(STORE, cost(0, requested=100), throttled=True)

        with patch(SLEEP, new_callable=AsyncMock) as sleep:
            assert await t.wait_if_needed(OTHER_STORE) == 0.0
        sleep.assert_not_awaited()

    async def test_the_wait_ends_on_its_own(self, clock):
        t = RateLimitTracker()
        await t.update_from_graphql_cost(STORE, cost(50, requested=102))

        clock.advance(1)

        with patch(SLEEP, new_callable=AsyncMock) as sleep:
            assert await t.wait_if_needed(STORE) == 0.0
        sleep.assert_not_awaited()

    def test_the_global_tracker_has_the_method(self):
        assert callable(rate_limit_module.rate_limit_tracker.update_from_graphql_cost)
