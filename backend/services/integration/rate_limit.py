# backend/services/integration/rate_limit.py

"""
Rate limit tracking for e-commerce APIs.

Proactively tracks API rate limits to avoid hitting them.

FIXED (2026-12-10): Shopify's call-limit header is found whatever the letter case of its
name (BUG-356: RetryableClient passes the names in lower case, the lookup used the
documented spelling and never matched), and a store marked as rate limited always has an
end time, so the flag clears on its own (BUG-357).

FIXED (2026-12-11): BUG-472. The GraphQL Admin API, which every Shopify request uses, limits
by query cost and reports its bucket in the body of each answer (extensions.cost), not in
the call-limit header, which is the REST Admin API's: nothing read it, so rapid or parallel
requests emptied the bucket and came back THROTTLED. ShopifyService._graphql() now hands
every answer's cost to RateLimitTracker.update_from_graphql_cost(): a store whose bucket is
nearly empty, or that was throttled, is rate limited until the bucket has refilled
(graphql_cost_wait_seconds), and its next request waits for that (wait_if_needed).

FIXED (2026-12-14): BUG-472 follow-up. The requestedQueryCost of a query Shopify refused for
its cost (error code MAX_COST_EXCEEDED) set the mark whenever it was within the limits this
module knows (1,000 points, the bucket's size): a refused query that ran nothing made the
store's next request wait for it. ShopifyService._graphql() now passes max_cost_exceeded for
such an answer, and that cost then sets no mark, whatever the figure; the reserve still does.
"""

import asyncio
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

logger = logging.getLogger(__name__)

# The longest wait_if_needed() ever sleeps, in seconds. The wait is slept inside a web
# request or a Celery task, and its length comes from what the remote store answers: a
# header, or the cost in the body of a GraphQL Admin API answer (graphql_cost_wait_seconds
# never asks for more than this).
#
# What the platforms themselves ask for is much shorter: Shopify's REST Admin API
# answers 429 with "Retry-After: 2.0"; its GraphQL Admin API refills an empty cost
# bucket within 20 seconds at the slowest restore rate; WooCommerce's core REST API has
# no rate limit, and its Store API limiter uses a 10-second window by default. A store
# that asks for more than this is not being throttled by its platform, and a call made
# after such a wait would still be refused: that wait is reported, not slept.
MAX_WAIT_SECONDS = 30.0

# A Retry-After longer than this (a day) is not believed at all.
LONGEST_BELIEVED_RETRY_AFTER_SECONDS = 86_400.0

# How long a store counts as rate limited when it does not say for how long: after a 429
# whose Retry-After is missing or cannot be used, and when Shopify's call-limit header shows
# the bucket (nearly) full. The flag used to be set with no end time: should_wait() stayed
# true and every later call for the store waited 1 s until the process restarted (BUG-357).
# 2 s is what Shopify's REST Admin API itself puts in Retry-After, and at its standard leak
# rate of 2 calls a second it frees 4 calls of a full bucket.
DEFAULT_BACKOFF_SECONDS = 2.0

# Shopify's call-limit header: "<calls made>/<bucket size>", e.g. "39/40".
SHOPIFY_CALL_LIMIT_HEADER = "X-Shopify-Shop-Api-Call-Limit"

# ── Shopify's GraphQL Admin API: a bucket of cost points (BUG-472) ──
#
# Each app and store has a bucket of points that refills at a steady rate, and Shopify runs
# a request only when the bucket holds the points the request asks for: it checks before it
# runs anything. Every answer reports the bucket in its body, extensions.cost:
#
#   {"requestedQueryCost": 101, "actualQueryCost": 46,
#    "throttleStatus": {"maximumAvailable": 2000.0, "currentlyAvailable": 1954, "restoreRate": 100.0}}
#
# maximumAvailable: the bucket's size; currentlyAvailable: the points left after this
# request; restoreRate: the points it gets back each second. A request the bucket cannot pay
# for is not run, and the answer (HTTP 200) is a GraphQL error whose extensions.code is
# "THROTTLED". The sizes go by plan (2,000 to 40,000 points), and every bucket refills from
# empty in 20 seconds.
#
# A bucket is nearly empty when it holds fewer points than the request just made asked for
# (a sync or a price push sends one request like it after another), or less than this share
# of its size: one second of restore on every plan, the backoff Shopify recommends.
GRAPHQL_RESERVE_FRACTION = 0.05

# The most a single query may ask for, on every plan. Shopify refuses a query that asks for
# more before it runs it, whatever the bucket holds (error MAX_COST_EXCEEDED): no wait helps
# that query, and the next request is another one, so its cost sets no mark (nor does a cost
# above the bucket's size, which no wait can reach either).
GRAPHQL_SINGLE_QUERY_MAX_COST = 1000.0


def _header_value(headers: Mapping[str, str] | None, name: str) -> str | None:
    """
    The text of header `name` in `headers`, its name matched whatever its letter case, or
    None when it is absent or not text.

    HTTP header names are case-insensitive. RetryableClient passes
    dict(response.headers.items()), whose names httpx gives in lower case
    ("x-shopify-shop-api-call-limit"), and a lookup by the documented spelling never matched
    it (BUG-356). An httpx.Headers matches any case itself. Linear in the number of fields.
    """
    if not headers:
        return None
    value = headers.get(name)
    if value is None:
        value = headers.get(name.lower())
    if value is None:
        wanted = name.lower()
        value = next((v for k, v in headers.items() if isinstance(k, str) and k.lower() == wanted), None)
    return value if isinstance(value, str) else None


def _retry_after_seconds(value: object) -> float | None:
    """
    A store's Retry-After as seconds, or None when it is missing or cannot be believed:
    not a number (the header may also be an HTTP date, which is not parsed here), not
    finite, negative, or longer than LONGEST_BELIEVED_RETRY_AFTER_SECONDS.
    """
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(seconds) or seconds < 0 or seconds > LONGEST_BELIEVED_RETRY_AFTER_SECONDS:
        return None
    return seconds


def _cost_points(value: object) -> float | None:
    """
    A figure from a GraphQL answer's cost (points, or points a second) as a float, or None
    when it is not a finite number of at least 0. Booleans are not numbers here, and an
    integer too large for a float is refused, not raised.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        points = float(value)
    except OverflowError:
        return None
    if not math.isfinite(points) or points < 0:
        return None
    return points


def graphql_cost_wait_seconds(cost: object, *, throttled: bool = False, max_cost_exceeded: bool = False) -> float:
    """
    How long a store's next GraphQL Admin API request should wait, in seconds, after an
    answer whose extensions.cost is `cost` (BUG-472; see GRAPHQL_RESERVE_FRACTION).

    0.0 while the bucket is not nearly empty. Otherwise the time the restore rate takes to
    bring currentlyAvailable up to the mark, the larger of requestedQueryCost and
    GRAPHQL_RESERVE_FRACTION of maximumAvailable, and never more than MAX_WAIT_SECONDS. A
    requestedQueryCost no bucket can pay (over GRAPHQL_SINGLE_QUERY_MAX_COST or over
    maximumAvailable) does not count: the reserve alone is the mark.

    `max_cost_exceeded`: the answer's errors say that Shopify refused the query for its cost
    (MAX_COST_EXCEEDED), before running it. Its requestedQueryCost does not count either,
    whatever the figure (BUG-472 follow-up): no wait helps that query, and the next request
    is another one. The reserve still counts.

    `throttled`: Shopify refused the request (THROTTLED). The mark then says how long until
    the bucket can pay for it again; when the cost cannot tell (no throttleStatus, no
    currentlyAvailable, no positive restoreRate, no gap), the wait is DEFAULT_BACKOFF_SECONDS,
    as after a 429 without a usable Retry-After. Without `throttled`, a cost that cannot be
    read asks for no wait, as before. Never raises: the answer is the remote's.
    """
    fallback = DEFAULT_BACKOFF_SECONDS if throttled else 0.0
    status = cost.get("throttleStatus") if isinstance(cost, Mapping) else None
    if not isinstance(status, Mapping):
        return fallback
    available = _cost_points(status.get("currentlyAvailable"))
    restore_rate = _cost_points(status.get("restoreRate"))
    if available is None or not restore_rate:
        return fallback
    requested = _cost_points(cost.get("requestedQueryCost")) or 0.0
    bucket = _cost_points(status.get("maximumAvailable")) or 0.0
    if max_cost_exceeded or requested > GRAPHQL_SINGLE_QUERY_MAX_COST or (bucket and requested > bucket):
        requested = 0.0  # refused before it ran, whatever the bucket holds (MAX_COST_EXCEEDED)
    gap = max(requested, GRAPHQL_RESERVE_FRACTION * bucket) - available
    if gap <= 0:
        return fallback
    return min(gap / restore_rate, MAX_WAIT_SECONDS)


@dataclass
class RateLimitState:
    """Track rate limit state for a store"""

    remaining: int | None = None
    limit: int | None = None
    reset_at: datetime | None = None
    is_limited: bool = False
    last_request_at: datetime | None = None

    def update_from_shopify_headers(self, headers: Mapping[str, str]):
        """Update state from Shopify response headers (names in any letter case)"""
        # Shopify: X-Shopify-Shop-Api-Call-Limit: 39/40
        call_limit = _header_value(headers, SHOPIFY_CALL_LIMIT_HEADER)
        if call_limit and "/" in call_limit:
            # The store writes this header: anything but "used/limit" is ignored.
            try:
                current, limit = (int(part) for part in call_limit.split("/"))
            except ValueError:
                pass
            else:
                if current >= 0 and limit > 0:
                    self.remaining = limit - current
                    self.limit = limit
                    self.is_limited = self.remaining <= 2
                    if self.is_limited:
                        # For a while, not until an answer says otherwise: the next answers
                        # may not carry the header (the GraphQL Admin API reports its cost in
                        # the body), and the flag would never clear (BUG-357).
                        self._limited_for_at_least(DEFAULT_BACKOFF_SECONDS)
        self.last_request_at = datetime.now(UTC)

    def update_from_graphql_cost(
        self, cost: object, *, throttled: bool = False, max_cost_exceeded: bool = False
    ) -> float:
        """
        Update state from a Shopify GraphQL Admin API answer's extensions.cost (BUG-472).

        When the answer calls for a wait (graphql_cost_wait_seconds: the bucket is nearly
        empty, or `throttled`), the store is rate limited for that long from now, or until the
        later end already known. A bucket with room changes nothing: it does not end a limit
        set for another reason (a 429), which ends on its own. `max_cost_exceeded`: the query
        was refused for its cost, which then sets no mark (graphql_cost_wait_seconds). Returns
        the wait the answer calls for, 0.0 for none.
        """
        wait = graphql_cost_wait_seconds(cost, throttled=throttled, max_cost_exceeded=max_cost_exceeded)
        if wait > 0:
            self._limited_for_at_least(wait)
        self.last_request_at = datetime.now(UTC)
        return wait

    def update_from_woocommerce_headers(self, headers: dict):
        """Update state from WooCommerce response headers"""
        # WooCommerce doesn't have standard rate limit headers
        self.last_request_at = datetime.now(UTC)

    def mark_rate_limited(self, retry_after: float | None = None):
        """
        Mark as rate limited (e.g., after receiving 429), until an end time after which the
        flag clears on its own (should_wait).

        `retry_after` is what the store's Retry-After header says, in seconds. A positive
        value that can be believed (see _retry_after_seconds) sets the end: that many
        seconds from now. Otherwise (missing, zero, or a value that cannot be believed) the
        store is limited for DEFAULT_BACKOFF_SECONDS, or until the later end already known.
        Such a 429 used to leave the flag with no end at all (BUG-357).
        """
        self.is_limited = True
        seconds = _retry_after_seconds(retry_after)
        if seconds:
            self.reset_at = datetime.now(UTC) + timedelta(seconds=seconds)
        else:
            self._limited_for_at_least(DEFAULT_BACKOFF_SECONDS)

    def _limited_for_at_least(self, seconds: float) -> None:
        """Rate limited until `seconds` from now, or until the later end already known."""
        self.is_limited = True
        until = datetime.now(UTC) + timedelta(seconds=seconds)
        if self.reset_at is None or self.reset_at < until:
            self.reset_at = until

    def should_wait(self) -> bool:
        """Check if we should wait before making a request"""
        if self.is_limited:
            if self.reset_at and datetime.now(UTC) > self.reset_at:
                self.is_limited = False
                return False
            return True
        return False

    def get_wait_time(self) -> float:
        """Get recommended wait time in seconds"""
        if not self.is_limited:
            return 0.0
        if self.reset_at:
            delta = (self.reset_at - datetime.now(UTC)).total_seconds()
            return max(0.0, delta)
        return 1.0


class RateLimitTracker:
    """
    Track rate limits per store to proactively avoid hitting limits.
    Thread-safe for use across async tasks.
    """

    def __init__(self):
        self._states: dict[str, RateLimitState] = {}
        self._lock = asyncio.Lock()

    async def get_state(self, store_url: str) -> RateLimitState:
        """Get rate limit state for a store"""
        async with self._lock:
            if store_url not in self._states:
                self._states[store_url] = RateLimitState()
            return self._states[store_url]

    async def update_from_response(self, store_url: str, headers: Mapping[str, str], platform: str = "shopify"):
        """Update rate limit state from response headers (names in any letter case)"""
        state = await self.get_state(store_url)
        async with self._lock:
            if platform == "shopify":
                state.update_from_shopify_headers(headers)
            elif platform == "woocommerce":
                state.update_from_woocommerce_headers(headers)

    async def update_from_graphql_cost(
        self, store_url: str, cost: object, *, throttled: bool = False, max_cost_exceeded: bool = False
    ) -> float:
        """
        Update a store's state from a Shopify GraphQL Admin API answer's extensions.cost
        (BUG-472; see RateLimitState.update_from_graphql_cost), under the key RetryableClient
        uses, so that the store's next request waits for the bucket (wait_if_needed). Returns
        the wait the answer calls for, 0.0 for none.
        """
        state = await self.get_state(store_url)
        async with self._lock:
            return state.update_from_graphql_cost(cost, throttled=throttled, max_cost_exceeded=max_cost_exceeded)

    async def mark_rate_limited(self, store_url: str, retry_after: float | None = None):
        """Mark a store as rate limited"""
        state = await self.get_state(store_url)
        async with self._lock:
            state.mark_rate_limited(retry_after)

        seconds = _retry_after_seconds(retry_after)
        if retry_after is not None and seconds is None:
            logger.warning(
                "Ignoring the Retry-After of %s: not a number of seconds between 0 and %.0f",
                store_url,
                LONGEST_BELIEVED_RETRY_AFTER_SECONDS,
            )
        elif seconds is not None and seconds > MAX_WAIT_SECONDS:
            logger.warning(
                "%s asks for %.0fs before the next call, more than the %.0fs a call waits: calls will not wait for it",
                store_url,
                seconds,
                MAX_WAIT_SECONDS,
            )

    async def wait_if_needed(self, store_url: str) -> float:
        """
        Wait if rate limited. Returns actual wait time.

        Never sleeps for longer than MAX_WAIT_SECONDS. When the store asks for more, this
        does not sleep at all and returns 0.0: the call goes ahead, and the store's own
        answer decides what becomes of it.
        """
        state = await self.get_state(store_url)
        if state.should_wait():
            wait_time = state.get_wait_time()
            if wait_time > MAX_WAIT_SECONDS:
                logger.info(
                    f"Rate limit active for {store_url} for another {wait_time:.0f}s, "
                    f"more than the {MAX_WAIT_SECONDS:.0f}s cap: not waiting"
                )
                return 0.0
            if wait_time > 0:
                logger.info(f"Rate limit active for {store_url}, waiting {wait_time:.2f}s")
                await asyncio.sleep(wait_time)
                return wait_time
        return 0.0

    async def clear(self, store_url: str):
        """Clear rate limit state for a store"""
        async with self._lock:
            if store_url in self._states:
                del self._states[store_url]


# Global instance
rate_limit_tracker = RateLimitTracker()
