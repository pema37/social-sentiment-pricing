"""
Tests for services/integration/rate_limit.py

Rate limit tracking — RateLimitState dataclass, RateLimitTracker, global instance.
Pure async logic, no DB dependencies.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest

from services.integration import rate_limit as rate_limit_module
from services.integration.rate_limit import (
    RateLimitState,
    RateLimitTracker,
    rate_limit_tracker,
)


# ──────────────────────────────────────────────
# RateLimitState — init / defaults
# ──────────────────────────────────────────────
class TestRateLimitStateInit:
    def test_defaults(self):
        s = RateLimitState()
        assert s.remaining is None
        assert s.limit is None
        assert s.reset_at is None
        assert s.is_limited is False
        assert s.last_request_at is None

    def test_custom_values(self):
        now = datetime.now(UTC)
        s = RateLimitState(
            remaining=10,
            limit=40,
            reset_at=now,
            is_limited=True,
            last_request_at=now,
        )
        assert s.remaining == 10
        assert s.limit == 40
        assert s.reset_at == now
        assert s.is_limited is True
        assert s.last_request_at == now

    def test_partial_override(self):
        s = RateLimitState(remaining=5)
        assert s.remaining == 5
        assert s.limit is None


# ──────────────────────────────────────────────
# RateLimitState — update_from_shopify_headers
# ──────────────────────────────────────────────
class TestUpdateFromShopifyHeaders:
    def test_parses_call_limit_header(self):
        s = RateLimitState()
        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "10/40"})
        assert s.remaining == 30  # 40 - 10
        assert s.limit == 40
        assert s.is_limited is False

    def test_near_limit_marks_limited(self):
        s = RateLimitState()
        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "38/40"})
        assert s.remaining == 2  # 40 - 38
        assert s.is_limited is True  # remaining <= 2

    def test_at_limit_marks_limited(self):
        s = RateLimitState()
        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "39/40"})
        assert s.remaining == 1
        assert s.is_limited is True

    def test_exact_threshold_marks_limited(self):
        s = RateLimitState()
        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "38/40"})
        assert s.remaining == 2
        assert s.is_limited is True  # <= 2

    def test_above_threshold_not_limited(self):
        s = RateLimitState()
        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "37/40"})
        assert s.remaining == 3
        assert s.is_limited is False

    def test_sets_last_request_at(self):
        s = RateLimitState()
        assert s.last_request_at is None

        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "5/40"})
        assert s.last_request_at is not None
        assert isinstance(s.last_request_at, datetime)

    def test_missing_header_no_crash(self):
        s = RateLimitState()
        s.update_from_shopify_headers({})
        assert s.remaining is None
        assert s.limit is None
        assert s.last_request_at is not None  # still set

    def test_header_without_slash_ignored(self):
        s = RateLimitState()
        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "noslash"})
        assert s.remaining is None
        assert s.limit is None

    def test_zero_current_calls(self):
        s = RateLimitState()
        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "0/40"})
        assert s.remaining == 40
        assert s.limit == 40
        assert s.is_limited is False

    def test_full_limit_hit(self):
        s = RateLimitState()
        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "40/40"})
        assert s.remaining == 0
        assert s.is_limited is True

    def test_updates_overwrite_previous(self):
        s = RateLimitState()
        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "38/40"})
        assert s.is_limited is True

        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "5/40"})
        assert s.remaining == 35
        assert s.is_limited is False


# ──────────────────────────────────────────────
# RateLimitState — update_from_woocommerce_headers
# ──────────────────────────────────────────────
class TestUpdateFromWooCommerceHeaders:
    def test_sets_last_request_at(self):
        s = RateLimitState()
        s.update_from_woocommerce_headers({})
        assert s.last_request_at is not None

    def test_no_rate_limit_fields_set(self):
        s = RateLimitState()
        s.update_from_woocommerce_headers({"some-header": "value"})
        assert s.remaining is None
        assert s.limit is None
        assert s.is_limited is False


# ──────────────────────────────────────────────
# RateLimitState — mark_rate_limited
# ──────────────────────────────────────────────
class TestMarkRateLimited:
    def test_sets_is_limited(self):
        s = RateLimitState()
        s.mark_rate_limited()
        assert s.is_limited is True

    def test_with_retry_after_sets_reset_at(self):
        s = RateLimitState()
        s.mark_rate_limited(retry_after=30)
        assert s.is_limited is True
        assert s.reset_at is not None

    # Changed 2026-12-10 (BUG-357): the three tests below asserted reset_at is None, a
    # rate-limit flag with no end time, which kept every later call for the store waiting
    # 1 s until the process restarted. Without a usable Retry-After the flag now ends
    # DEFAULT_BACKOFF_SECONDS from now.
    def test_without_retry_after_the_default_backoff_sets_reset_at(self):
        s = RateLimitState()
        before = datetime.now(UTC)
        s.mark_rate_limited()
        backoff = timedelta(seconds=rate_limit_module.DEFAULT_BACKOFF_SECONDS)
        assert before + backoff <= s.reset_at <= datetime.now(UTC) + backoff

    def test_retry_after_zero(self):
        """retry_after=0 is not a positive number of seconds: the default backoff, as without one"""
        s = RateLimitState()
        before = datetime.now(UTC)
        s.mark_rate_limited(retry_after=0)
        assert s.is_limited is True
        assert s.reset_at >= before + timedelta(seconds=rate_limit_module.DEFAULT_BACKOFF_SECONDS)

    def test_retry_after_none(self):
        s = RateLimitState()
        s.mark_rate_limited(retry_after=None)
        assert s.reset_at is not None
        assert 0 < s.get_wait_time() <= rate_limit_module.DEFAULT_BACKOFF_SECONDS


# ──────────────────────────────────────────────
# RateLimitState — should_wait
# ──────────────────────────────────────────────
class TestShouldWait:
    def test_not_limited_returns_false(self):
        s = RateLimitState()
        assert s.should_wait() is False

    def test_limited_no_reset_returns_true(self):
        s = RateLimitState(is_limited=True)
        assert s.should_wait() is True

    def test_limited_future_reset_returns_true(self):
        s = RateLimitState(
            is_limited=True,
            reset_at=datetime.now(UTC) + timedelta(seconds=30),
        )
        assert s.should_wait() is True

    def test_limited_past_reset_returns_false_and_clears(self):
        s = RateLimitState(
            is_limited=True,
            reset_at=datetime.now(UTC) - timedelta(seconds=10),
        )
        assert s.should_wait() is False
        assert s.is_limited is False  # auto-cleared

    def test_not_limited_with_reset_at_returns_false(self):
        s = RateLimitState(
            is_limited=False,
            reset_at=datetime.now(UTC) + timedelta(seconds=30),
        )
        assert s.should_wait() is False


# ──────────────────────────────────────────────
# RateLimitState — get_wait_time
# ──────────────────────────────────────────────
class TestGetWaitTime:
    def test_not_limited_returns_zero(self):
        s = RateLimitState()
        assert s.get_wait_time() == 0.0

    def test_limited_no_reset_returns_one(self):
        s = RateLimitState(is_limited=True)
        assert s.get_wait_time() == 1.0

    def test_limited_future_reset_returns_positive(self):
        s = RateLimitState(
            is_limited=True,
            reset_at=datetime.now(UTC) + timedelta(seconds=10),
        )
        wait = s.get_wait_time()
        assert 9.0 <= wait <= 11.0  # allow clock drift

    def test_limited_past_reset_returns_zero(self):
        s = RateLimitState(
            is_limited=True,
            reset_at=datetime.now(UTC) - timedelta(seconds=10),
        )
        assert s.get_wait_time() == 0.0

    def test_limited_reset_at_now_returns_near_zero(self):
        s = RateLimitState(
            is_limited=True,
            reset_at=datetime.now(UTC),
        )
        assert s.get_wait_time() <= 0.1


# ──────────────────────────────────────────────
# RateLimitTracker — init
# ──────────────────────────────────────────────
class TestRateLimitTrackerInit:
    def test_empty_states(self):
        t = RateLimitTracker()
        assert t._states == {}

    def test_has_lock(self):
        t = RateLimitTracker()
        assert isinstance(t._lock, asyncio.Lock)


# ──────────────────────────────────────────────
# RateLimitTracker — get_state
# ──────────────────────────────────────────────
class TestGetState:
    @pytest.mark.asyncio
    async def test_creates_new_state(self):
        t = RateLimitTracker()
        state = await t.get_state("store-1")
        assert isinstance(state, RateLimitState)

    @pytest.mark.asyncio
    async def test_returns_same_instance(self):
        t = RateLimitTracker()
        s1 = await t.get_state("store-1")
        s2 = await t.get_state("store-1")
        assert s1 is s2

    @pytest.mark.asyncio
    async def test_different_stores_different_states(self):
        t = RateLimitTracker()
        s1 = await t.get_state("store-1")
        s2 = await t.get_state("store-2")
        assert s1 is not s2


# ──────────────────────────────────────────────
# RateLimitTracker — update_from_response
# ──────────────────────────────────────────────
class TestUpdateFromResponse:
    @pytest.mark.asyncio
    async def test_shopify_update(self):
        t = RateLimitTracker()
        await t.update_from_response(
            "store-1",
            {"X-Shopify-Shop-Api-Call-Limit": "10/40"},
            platform="shopify",
        )
        state = await t.get_state("store-1")
        assert state.remaining == 30
        assert state.limit == 40

    @pytest.mark.asyncio
    async def test_woocommerce_update(self):
        t = RateLimitTracker()
        await t.update_from_response(
            "woo-store",
            {},
            platform="woocommerce",
        )
        state = await t.get_state("woo-store")
        assert state.last_request_at is not None

    @pytest.mark.asyncio
    async def test_default_platform_is_shopify(self):
        t = RateLimitTracker()
        await t.update_from_response(
            "store-1",
            {"X-Shopify-Shop-Api-Call-Limit": "5/40"},
        )
        state = await t.get_state("store-1")
        assert state.remaining == 35

    @pytest.mark.asyncio
    async def test_unknown_platform_no_crash(self):
        t = RateLimitTracker()
        # Unknown platform — should not update rate limit fields
        await t.update_from_response(
            "store-1",
            {"some": "header"},
            platform="bigcommerce",
        )
        state = await t.get_state("store-1")
        assert state.remaining is None


# ──────────────────────────────────────────────
# RateLimitTracker — mark_rate_limited
# ──────────────────────────────────────────────
class TestTrackerMarkRateLimited:
    @pytest.mark.asyncio
    async def test_marks_store_limited(self):
        t = RateLimitTracker()
        await t.mark_rate_limited("store-1")
        state = await t.get_state("store-1")
        assert state.is_limited is True

    @pytest.mark.asyncio
    async def test_with_retry_after(self):
        t = RateLimitTracker()
        await t.mark_rate_limited("store-1", retry_after=60)
        state = await t.get_state("store-1")
        assert state.is_limited is True
        assert state.reset_at is not None

    @pytest.mark.asyncio
    async def test_creates_state_if_needed(self):
        t = RateLimitTracker()
        await t.mark_rate_limited("new-store")
        assert "new-store" in t._states


# ──────────────────────────────────────────────
# RateLimitTracker — wait_if_needed
# ──────────────────────────────────────────────
class TestWaitIfNeeded:
    @pytest.mark.asyncio
    async def test_no_wait_when_not_limited(self):
        t = RateLimitTracker()
        wait = await t.wait_if_needed("store-1")
        assert wait == 0.0

    @pytest.mark.asyncio
    async def test_waits_when_limited_with_reset(self):
        t = RateLimitTracker()
        state = await t.get_state("store-1")
        state.is_limited = True
        state.reset_at = datetime.now(UTC) + timedelta(seconds=0.1)

        with patch("services.integration.rate_limit.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            wait = await t.wait_if_needed("store-1")
            mock_sleep.assert_called_once()
            assert wait > 0

    @pytest.mark.asyncio
    async def test_returns_zero_when_limited_but_past_reset(self):
        t = RateLimitTracker()
        state = await t.get_state("store-1")
        state.is_limited = True
        state.reset_at = datetime.now(UTC) - timedelta(seconds=10)

        wait = await t.wait_if_needed("store-1")
        assert wait == 0.0

    @pytest.mark.asyncio
    async def test_limited_no_reset_waits_default(self):
        t = RateLimitTracker()
        state = await t.get_state("store-1")
        state.is_limited = True
        # No reset_at, get_wait_time returns 1.0

        with patch("services.integration.rate_limit.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            wait = await t.wait_if_needed("store-1")
            mock_sleep.assert_called_once()
            assert wait == 1.0


# ──────────────────────────────────────────────
# RateLimitTracker — clear
# ──────────────────────────────────────────────
class TestClear:
    @pytest.mark.asyncio
    async def test_clears_state(self):
        t = RateLimitTracker()
        await t.get_state("store-1")
        assert "store-1" in t._states

        await t.clear("store-1")
        assert "store-1" not in t._states

    @pytest.mark.asyncio
    async def test_clear_nonexistent_no_error(self):
        t = RateLimitTracker()
        await t.clear("nonexistent")  # should not raise

    @pytest.mark.asyncio
    async def test_clear_one_keeps_others(self):
        t = RateLimitTracker()
        await t.get_state("store-1")
        await t.get_state("store-2")

        await t.clear("store-1")
        assert "store-1" not in t._states
        assert "store-2" in t._states


# ──────────────────────────────────────────────
# Global instance
# ──────────────────────────────────────────────
class TestGlobalInstance:
    def test_exists(self):
        assert rate_limit_tracker is not None

    def test_is_tracker(self):
        assert isinstance(rate_limit_tracker, RateLimitTracker)


# ──────────────────────────────────────────────
# Edge cases
# ──────────────────────────────────────────────
class TestEdgeCases:
    def test_shopify_header_large_numbers(self):
        s = RateLimitState()
        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "999/1000"})
        assert s.remaining == 1
        assert s.limit == 1000
        assert s.is_limited is True

    def test_shopify_header_single_call(self):
        s = RateLimitState()
        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "1/40"})
        assert s.remaining == 39

    @pytest.mark.asyncio
    async def test_concurrent_state_access(self):
        """Multiple coroutines accessing the same store state"""
        t = RateLimitTracker()

        async def access_state(store: str):
            return await t.get_state(store)

        results = await asyncio.gather(
            access_state("store-1"),
            access_state("store-1"),
            access_state("store-1"),
        )

        # All should return the same instance
        assert results[0] is results[1]
        assert results[1] is results[2]

    def test_should_wait_then_get_wait_time_consistency(self):
        """If should_wait returns True, get_wait_time should return > 0"""
        s = RateLimitState(
            is_limited=True,
            reset_at=datetime.now(UTC) + timedelta(seconds=5),
        )
        assert s.should_wait() is True
        assert s.get_wait_time() > 0

    def test_should_wait_false_get_wait_time_zero(self):
        s = RateLimitState()
        assert s.should_wait() is False
        assert s.get_wait_time() == 0.0

    @pytest.mark.asyncio
    async def test_full_lifecycle(self):
        """Simulate: normal → rate limited → wait → cleared"""
        t = RateLimitTracker()

        # 1. Normal requests
        await t.update_from_response(
            "shop-1",
            {"X-Shopify-Shop-Api-Call-Limit": "5/40"},
        )
        state = await t.get_state("shop-1")
        assert state.is_limited is False
        assert await t.wait_if_needed("shop-1") == 0.0

        # 2. Approaching limit
        await t.update_from_response(
            "shop-1",
            {"X-Shopify-Shop-Api-Call-Limit": "38/40"},
        )
        assert state.is_limited is True

        # 3. Hit 429 response
        await t.mark_rate_limited("shop-1", retry_after=1)

        # 4. Clear
        await t.clear("shop-1")
        assert "shop-1" not in t._states


# ──────────────────────────────────────────────
# The store does not decide how long a call sleeps
# ──────────────────────────────────────────────
#
# Retry-After and X-Shopify-Shop-Api-Call-Limit are written by the remote store. A
# 429 with "Retry-After: 86400" used to make the next call for that store sleep for a
# day, inside a web request or a Celery task.

STORE = "https://store-1.example"
SLEEP = "services.integration.rate_limit.asyncio.sleep"


def _warnings(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == rate_limit_module.logger.name and record.levelno == logging.WARNING
    ]


class TestRetryAfterIsCheckedAtTheSource:
    @pytest.mark.parametrize(
        "retry_after",
        [
            pytest.param(-1, id="negative"),
            pytest.param(-0.5, id="negative fraction"),
            pytest.param(float("nan"), id="nan"),
            pytest.param(float("inf"), id="inf"),
            pytest.param(float("-inf"), id="-inf"),
            pytest.param(86_401, id="more than a day"),
            pytest.param(10**12, id="10**12"),  # used to raise OverflowError: date value out of range
            pytest.param(10**400, id="too large for a float"),
            pytest.param("Wed, 21 Oct 2026 07:28:00 GMT", id="HTTP date"),  # the header's other form: not parsed here
            pytest.param("soon", id="word"),
            pytest.param("", id="empty text"),
            pytest.param([30], id="list"),
            pytest.param(object(), id="object"),
        ],
    )
    def test_value_that_cannot_be_believed_is_ignored(self, retry_after):
        s = RateLimitState()

        s.mark_rate_limited(retry_after)

        # as after a 429 without the header: limited for the default backoff, then not
        # (changed 2026-12-10, BUG-357: this asserted reset_at is None and a 1 s wait for good)
        assert s.is_limited is True
        assert s.reset_at is not None
        assert 0 < s.get_wait_time() <= rate_limit_module.DEFAULT_BACKOFF_SECONDS

    def test_ignored_value_keeps_the_time_already_known(self):
        s = RateLimitState()
        s.mark_rate_limited(20)
        known = s.reset_at

        s.mark_rate_limited(-5)

        assert s.reset_at == known
        assert s.should_wait() is True

    @pytest.mark.parametrize(
        ("retry_after", "seconds"),
        [(2, 2.0), (2.0, 2.0), ("2.0", 2.0), (" 7 ", 7.0), (0.25, 0.25), (3600, 3600.0), (86_400, 86_400.0)],
    )
    def test_number_of_seconds_is_taken(self, retry_after, seconds):
        """Also as text: Shopify documents "Retry-After: 2.0"."""
        s = RateLimitState()
        before = datetime.now(UTC)

        s.mark_rate_limited(retry_after)

        after = datetime.now(UTC)
        assert before + timedelta(seconds=seconds) <= s.reset_at <= after + timedelta(seconds=seconds)

    @pytest.mark.asyncio
    async def test_ignored_value_is_reported(self, caplog):
        t = RateLimitTracker()

        with caplog.at_level(logging.WARNING, logger=rate_limit_module.logger.name):
            await t.mark_rate_limited(STORE, -5)

        assert len(_warnings(caplog)) == 1
        assert STORE in _warnings(caplog)[0]
        assert "Retry-After" in _warnings(caplog)[0]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("retry_after", [None, 0, 2, 20, "the cap"])
    async def test_ordinary_answers_are_not_reported(self, caplog, retry_after):
        if retry_after == "the cap":
            retry_after = rate_limit_module.MAX_WAIT_SECONDS
        t = RateLimitTracker()

        with caplog.at_level(logging.WARNING, logger=rate_limit_module.logger.name):
            await t.mark_rate_limited(STORE, retry_after)

        assert _warnings(caplog) == []


class TestWaitIsCapped:
    def test_cap_covers_what_the_platforms_document(self):
        """
        Shopify's REST Admin API answers 429 with "Retry-After: 2.0"; its GraphQL Admin
        API refills an empty cost bucket within 20 seconds at the slowest restore rate;
        WooCommerce's Store API limiter uses a 10-second window by default (the core
        REST API has none). Longer than the retry helper's own longest pause (60 s,
        RetryConfig.max_delay) it must not be: the wait is slept inside a request.
        """
        assert 20 <= rate_limit_module.MAX_WAIT_SECONDS <= 60

    @pytest.mark.asyncio
    @pytest.mark.parametrize("retry_after", [1, 2, 20])
    async def test_wait_within_the_cap_is_slept_in_full(self, retry_after):
        t = RateLimitTracker()
        await t.mark_rate_limited(STORE, retry_after)

        with patch(SLEEP, new_callable=AsyncMock) as sleep:
            waited = await t.wait_if_needed(STORE)

        sleep.assert_awaited_once()
        assert retry_after - 1 < sleep.await_args.args[0] <= retry_after
        assert waited == sleep.await_args.args[0]

    @pytest.mark.asyncio
    async def test_wait_of_exactly_the_cap_is_slept(self):
        t = RateLimitTracker()
        state = await t.get_state(STORE)
        state.is_limited = True
        cap = rate_limit_module.MAX_WAIT_SECONDS

        with patch.object(state, "get_wait_time", return_value=cap), patch(SLEEP, new_callable=AsyncMock) as sleep:
            waited = await t.wait_if_needed(STORE)

        sleep.assert_awaited_once_with(cap)
        assert waited == cap

    @pytest.mark.asyncio
    @pytest.mark.parametrize("retry_after", [31, 60, 3600, 86_400])
    async def test_longer_wait_is_not_slept_at_all(self, retry_after, caplog):
        t = RateLimitTracker()
        await t.mark_rate_limited(STORE, retry_after)

        with (
            patch(SLEEP, new_callable=AsyncMock) as sleep,
            caplog.at_level(logging.INFO, logger=rate_limit_module.logger.name),
        ):
            # a loop over many products asks before every one of them
            waits = [await t.wait_if_needed(STORE) for _ in range(3)]

        sleep.assert_not_awaited()
        assert waits == [0.0, 0.0, 0.0]
        skipped = [record.getMessage() for record in caplog.records if "not waiting" in record.getMessage()]
        assert len(skipped) == 3
        assert STORE in skipped[0]
        # Not waiting changes nothing about what is known: the store is still limited.
        state = await t.get_state(STORE)
        assert state.is_limited is True
        assert state.get_wait_time() > rate_limit_module.MAX_WAIT_SECONDS

    @pytest.mark.asyncio
    async def test_no_sleep_exceeds_the_cap_whatever_the_state_says(self):
        """The cap is in wait_if_needed itself, not only where Retry-After comes in."""
        t = RateLimitTracker()
        state = await t.get_state(STORE)
        state.is_limited = True
        state.reset_at = datetime.now(UTC) + timedelta(days=365)

        with patch(SLEEP, new_callable=AsyncMock) as sleep:
            waited = await t.wait_if_needed(STORE)

        sleep.assert_not_awaited()
        assert waited == 0.0

    @pytest.mark.asyncio
    async def test_store_that_asks_for_more_is_reported(self, caplog):
        t = RateLimitTracker()

        with caplog.at_level(logging.WARNING, logger=rate_limit_module.logger.name):
            await t.mark_rate_limited(STORE, 3600)

        assert len(_warnings(caplog)) == 1
        assert STORE in _warnings(caplog)[0]
        assert "3600" in _warnings(caplog)[0]


class TestShopifyCallLimitFromAStoreThatLies:
    @pytest.mark.parametrize(
        "value",
        [
            "abc/def",
            "39/forty",
            "/40",
            "39/",
            "1/2/3",
            "39/40/",
            "3.5/40",
            "-1/40",
            "39/0",
            "39/-40",
            "9" * 5000 + "/40",  # more digits than int() converts
        ],
        ids=lambda value: value[:12],
    )
    def test_malformed_or_impossible_value_is_ignored(self, value):
        s = RateLimitState(remaining=30, limit=40)

        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": value})  # used to raise ValueError

        assert (s.remaining, s.limit, s.is_limited) == (30, 40, False)
        assert s.last_request_at is not None

    def test_more_calls_than_the_limit_still_marks_limited(self):
        s = RateLimitState()

        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "45/40"})

        assert (s.remaining, s.limit, s.is_limited) == (-5, 40, True)
