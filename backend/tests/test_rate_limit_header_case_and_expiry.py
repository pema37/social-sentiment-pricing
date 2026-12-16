"""
services/integration/rate_limit.py: Shopify's call-limit header is read whatever the letter
case of its name (BUG-356), and a rate-limit flag always clears on its own (BUG-357).

BUG-356: RetryableClient hands the tracker dict(response.headers.items()), whose names httpx
gives in lower case ("x-shopify-shop-api-call-limit"). The tracker looked the header up as
"X-Shopify-Shop-Api-Call-Limit" and never found it, so the slow-down near the call limit
never engaged.

BUG-357: a 429 without a usable Retry-After set the flag and no end time. should_wait()
stayed true and get_wait_time() said 1 s for good: every later call for that store waited
1 s until the process restarted. The flag now ends DEFAULT_BACKOFF_SECONDS after such a
429; a usable Retry-After still decides the end itself.

Time is a clock the tests move (rate_limit.datetime is replaced); asyncio.sleep is mocked.
"""

import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from services.integration import rate_limit as rate_limit_module
from services.integration.rate_limit import RateLimitState, RateLimitTracker

STORE = "https://my-store.myshopify.com"
START = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
SLEEP = "services.integration.rate_limit.asyncio.sleep"
# Longer than any wait a call sleeps (rate_limit.MAX_WAIT_SECONDS), so longer than the default backoff too.
WELL_PAST_ANY_DEFAULT = rate_limit_module.MAX_WAIT_SECONDS + 1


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


# ──────────────────────────────────────────────
# BUG-356: the call-limit header, whatever the case of its name
# ──────────────────────────────────────────────


class TestCallLimitHeaderNameInAnyCase:
    @pytest.mark.parametrize(
        "name",
        [
            pytest.param("x-shopify-shop-api-call-limit", id="lower case (what RetryableClient passes)"),
            pytest.param("X-Shopify-Shop-Api-Call-Limit", id="as Shopify documents it"),
            pytest.param("X-SHOPIFY-SHOP-API-CALL-LIMIT", id="upper case"),
            pytest.param("x-Shopify-shop-API-call-Limit", id="mixed"),
        ],
    )
    def test_the_header_is_read_whatever_the_case_of_its_name(self, name):
        s = RateLimitState()

        s.update_from_shopify_headers({"content-type": "application/json", name: "39/40"})

        assert (s.remaining, s.limit, s.is_limited) == (1, 40, True)

    def test_a_bucket_with_room_is_read_in_lower_case_too(self):
        s = RateLimitState()

        s.update_from_shopify_headers({"x-shopify-shop-api-call-limit": "10/40"})

        assert (s.remaining, s.limit, s.is_limited) == (30, 40, False)

    def test_httpx_headers_are_read_as_well(self):
        s = RateLimitState()

        s.update_from_shopify_headers(httpx.Headers({"X-Shopify-Shop-Api-Call-Limit": "10/40"}))

        assert (s.remaining, s.limit) == (30, 40)

    @pytest.mark.asyncio
    async def test_the_tracker_reads_the_headers_the_way_retryable_client_passes_them(self):
        """http_client: dict(response.headers.items()), every name in lower case."""
        response = httpx.Response(200, headers={"X-Shopify-Shop-Api-Call-Limit": "38/40"})
        headers = dict(response.headers.items())
        assert "x-shopify-shop-api-call-limit" in headers  # what httpx does with the name
        t = RateLimitTracker()

        await t.update_from_response(STORE, headers, "shopify")

        state = await t.get_state(STORE)
        assert (state.remaining, state.limit, state.is_limited) == (2, 40, True)

    @pytest.mark.parametrize("value", [None, b"39/40", 39, ["39/40"]], ids=["None", "bytes", "int", "list"])
    def test_a_value_that_is_not_text_is_ignored(self, value):
        s = RateLimitState(remaining=30, limit=40)

        s.update_from_shopify_headers({"x-shopify-shop-api-call-limit": value})

        assert (s.remaining, s.limit, s.is_limited) == (30, 40, False)
        assert s.last_request_at is not None

    def test_an_answer_without_the_header_changes_nothing(self):
        s = RateLimitState(remaining=30, limit=40)

        s.update_from_shopify_headers({"content-type": "application/json", "x-request-id": "abc"})

        assert (s.remaining, s.limit, s.is_limited) == (30, 40, False)

    def test_many_header_fields_are_read_in_linear_time(self):
        """The 13,000 fields of tests/test_http_client.py, without the call-limit header among them."""
        headers = {f"x-{i}": "v" for i in range(13_000)}
        s = RateLimitState()

        started = time.process_time()
        s.update_from_shopify_headers(headers)
        elapsed = time.process_time() - started

        assert s.remaining is None
        assert elapsed < 0.5, elapsed


# ──────────────────────────────────────────────
# BUG-357: the flag clears on its own
# ──────────────────────────────────────────────


class TestTheRateLimitFlagClearsOnItsOwn:
    @pytest.mark.parametrize(
        "retry_after",
        [
            pytest.param(None, id="no Retry-After"),
            pytest.param("soon", id="text"),
            pytest.param("Wed, 21 Oct 2026 07:28:00 GMT", id="HTTP date"),
            pytest.param(-1, id="negative"),
            pytest.param(float("nan"), id="nan"),
            pytest.param(86_401, id="more than a day"),
            pytest.param(0, id="zero"),  # not a positive number of seconds: as http_client.retry_after_seconds reads it
        ],
    )
    def test_a_429_without_a_usable_retry_after_ends_after_the_default_backoff(self, clock, backoff, retry_after):
        s = RateLimitState()

        s.mark_rate_limited(retry_after)

        assert s.is_limited is True
        assert s.reset_at == START + timedelta(seconds=backoff)
        assert s.should_wait() is True
        assert s.get_wait_time() == backoff

        clock.advance(backoff - 0.5)
        assert s.should_wait() is True
        assert s.get_wait_time() == pytest.approx(0.5)

        clock.advance(1)
        assert s.should_wait() is False
        assert s.is_limited is False
        assert s.get_wait_time() == 0.0

    def test_without_retry_after_the_flag_does_not_outlive_any_wait(self, clock):
        """What used to happen: still limited, 1 s per call, however long afterwards."""
        s = RateLimitState()
        s.mark_rate_limited(None)

        clock.advance(WELL_PAST_ANY_DEFAULT)

        assert s.should_wait() is False
        assert s.get_wait_time() == 0.0

    def test_the_default_backoff_is_one_a_call_actually_sleeps(self, backoff):
        """A default longer than the cap would not be slept at all (wait_if_needed), and could not end sooner."""
        assert 0 < backoff <= rate_limit_module.MAX_WAIT_SECONDS

    @pytest.mark.parametrize(("retry_after", "seconds"), [(20, 20.0), ("2.0", 2.0), (0.25, 0.25), (3600, 3600.0)])
    def test_a_usable_retry_after_still_decides_the_end(self, clock, retry_after, seconds):
        s = RateLimitState()

        s.mark_rate_limited(retry_after)

        assert s.reset_at == START + timedelta(seconds=seconds)
        clock.advance(seconds - 0.1)
        assert s.should_wait() is True
        clock.advance(0.2)
        assert s.should_wait() is False

    def test_a_later_answer_without_retry_after_does_not_shorten_a_known_wait(self, clock):
        s = RateLimitState()
        s.mark_rate_limited(20)

        clock.advance(1)
        s.mark_rate_limited(None)

        assert s.reset_at == START + timedelta(seconds=20)

    def test_a_429_after_the_known_wait_has_ended_limits_the_store_again(self, clock, backoff):
        """The old end time was in the past: should_wait() cleared the new flag at once."""
        s = RateLimitState()
        s.mark_rate_limited(1)
        clock.advance(5)
        assert s.should_wait() is False

        s.mark_rate_limited(None)

        assert s.should_wait() is True
        assert s.reset_at == clock.current + timedelta(seconds=backoff)

    def test_a_later_usable_retry_after_replaces_the_default(self, clock):
        s = RateLimitState()
        s.mark_rate_limited(None)

        s.mark_rate_limited(10)

        assert s.reset_at == START + timedelta(seconds=10)

    def test_a_nearly_full_call_limit_ends_on_its_own_too(self, clock, backoff):
        """
        Once BUG-356 is fixed the header sets the flag as well, and the next answers may
        not carry it (the GraphQL Admin API reports its cost in the body).
        """
        s = RateLimitState()

        s.update_from_shopify_headers({"X-Shopify-Shop-Api-Call-Limit": "39/40"})

        assert s.should_wait() is True
        assert s.reset_at == START + timedelta(seconds=backoff)
        clock.advance(WELL_PAST_ANY_DEFAULT)
        assert s.should_wait() is False

    def test_a_nearly_full_call_limit_does_not_shorten_a_429s_wait(self, clock):
        s = RateLimitState()
        s.mark_rate_limited(20)

        s.update_from_shopify_headers({"x-shopify-shop-api-call-limit": "40/40"})

        assert s.reset_at == START + timedelta(seconds=20)
        assert s.should_wait() is True

    def test_a_bucket_with_room_clears_the_flag_at_once(self, clock):
        s = RateLimitState()
        s.mark_rate_limited(None)

        s.update_from_shopify_headers({"x-shopify-shop-api-call-limit": "5/40"})

        assert s.should_wait() is False


class TestTheTrackerStopsWaiting:
    @pytest.mark.asyncio
    async def test_calls_long_after_a_429_without_retry_after_do_not_wait(self, clock):
        """What used to happen: 1 s before every call for that store, until the process restarted."""
        t = RateLimitTracker()
        await t.mark_rate_limited(STORE)  # a 429 without Retry-After

        with patch(SLEEP, new_callable=AsyncMock) as sleep:
            first = await t.wait_if_needed(STORE)
            clock.advance(WELL_PAST_ANY_DEFAULT)
            later = [await t.wait_if_needed(STORE) for _ in range(3)]

        assert 0 < first <= rate_limit_module.MAX_WAIT_SECONDS
        sleep.assert_awaited_once_with(first)
        assert later == [0.0, 0.0, 0.0]

    @pytest.mark.asyncio
    async def test_the_next_call_waits_out_the_default_backoff(self, clock, backoff):
        t = RateLimitTracker()
        await t.mark_rate_limited(STORE)

        with patch(SLEEP, new_callable=AsyncMock) as sleep:
            first = await t.wait_if_needed(STORE)
            clock.advance(backoff + 0.5)
            later = await t.wait_if_needed(STORE)

        assert first == backoff
        sleep.assert_awaited_once_with(backoff)
        assert later == 0.0

    @pytest.mark.asyncio
    async def test_a_store_that_kept_answering_429_without_retry_after_is_paced_not_stuck(self, clock, backoff):
        t = RateLimitTracker()

        with patch(SLEEP, new_callable=AsyncMock) as sleep:
            for _ in range(3):
                await t.mark_rate_limited(STORE)
                assert await t.wait_if_needed(STORE) == backoff
                clock.advance(backoff)  # the wait, slept
            clock.advance(0.001)
            assert await t.wait_if_needed(STORE) == 0.0

        assert sleep.await_count == 3
