"""
What Shopify says in its response headers reaches the code that acts on it.

BUG-463: ShopifyService pins API_VERSION ("2025-10") while shopify.app.toml registers the
webhooks at "2026-01". For a version that is not available any more Shopify still answers,
from the oldest version it supports, with a normal 200, and says so only in the
X-Shopify-API-Version response header, which nothing read. ShopifyService._graphql now logs
a WARNING naming the shop, the requested and the served version when they differ, once per
(shop, served version) per process. The version itself is not changed here.

BUG-356: RetryableClient hands the rate-limit tracker dict(response.headers.items()), whose
names httpx gives in lower case; the tracker looked up "X-Shopify-Shop-Api-Call-Limit" and
never found it.

BUG-357: a 429 without a usable Retry-After left the store marked as rate limited for good:
every later call for it waited 1 s until the process restarted.

The real service, RetryableClient and rate-limit tracker; Shopify behind an
httpx.MockTransport (conftest.py). Application modules are imported inside fixtures and
tests (see conftest.real_application_modules).
"""

import importlib
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest

SHOP = "my-store.myshopify.com"
OTHER_SHOP = "other-store.myshopify.com"
TOKEN = "shpat_the_merchants_access_token"
QUERY = "{ shop { id } }"
DATA = {"shop": {"id": "gid://shopify/Shop/1"}}
LOGGER = "services.integration.shopify_service"
VERSION_HEADER = "X-Shopify-API-Version"


def _module(name: str):
    return importlib.import_module(name)


@pytest.fixture
def shopify(network, monkeypatch):
    """
    The service module, with no (shop, served version) pair reported yet: the pairs are
    remembered per process, so each test starts from an empty set of its own.
    """
    module = _module("services.integration.shopify_service")
    monkeypatch.setattr(module, "_api_version_mismatches", set(), raising=False)
    return module


@pytest.fixture
def requested(shopify) -> str:
    return shopify.ShopifyService.API_VERSION


@pytest.fixture
def served(requested) -> str:
    """Another version than the one requested: the webhooks' version in shopify.app.toml."""
    return _other_versions(requested)[0]


@pytest.fixture
def also_served(requested) -> list[str]:
    """Two more versions, different from the requested one and from `served`."""
    return _other_versions(requested)[1:3]


def _other_versions(requested: str) -> list[str]:
    return [version for version in ("2026-01", "2026-04", "2026-07", "2026-10") if version != requested]


def _graphql_url(shopify, shop: str = SHOP) -> str:
    return f"https://{shop}/admin/api/{shopify.ShopifyService.API_VERSION}/graphql.json"


def _answer(network, shopify, shop: str = SHOP, status: int = 200, headers=None, body=None) -> None:
    network.answer(
        "POST",
        _graphql_url(shopify, shop),
        httpx.Response(status, headers=headers or {}, json={"data": DATA} if body is None else body),
    )


async def _query(shopify, shop: str = SHOP):
    """One _graphql call on a real RetryableClient that does not retry."""
    http_client = _module("services.integration.http_client")
    retry = _module("services.integration.retry")
    async with http_client.RetryableClient(shop, "shopify", retry.RetryConfig(max_retries=0), timeout=5.0) as rc:
        return await shopify.ShopifyService()._graphql(rc, shop, TOKEN, QUERY)


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]


# ──────────────────────────────────────────────
# BUG-463: the version that served the request
# ──────────────────────────────────────────────


class TestTheServedApiVersionIsChecked:
    async def test_an_answer_from_another_version_is_reported(self, shopify, network, caplog, requested, served):
        _answer(network, shopify, headers={VERSION_HEADER: served})

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            data = await _query(shopify)

        assert data == DATA  # the answer is used as before
        [warning] = _warnings(caplog)
        assert SHOP in warning
        assert requested in warning
        assert served in warning

    async def test_the_same_shop_and_version_is_reported_once(self, shopify, network, caplog, served):
        _answer(network, shopify, headers={VERSION_HEADER: served})

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            for _ in range(3):
                await _query(shopify)

        assert len(_warnings(caplog)) == 1
        assert len(network.requests) == 3

    async def test_each_shop_and_each_served_version_is_reported_once(
        self, shopify, network, caplog, served, also_served
    ):
        with caplog.at_level(logging.WARNING, logger=LOGGER):
            for version in (served, also_served[0], served):
                _answer(network, shopify, headers={VERSION_HEADER: version})
                await _query(shopify)
            _answer(network, shopify, shop=OTHER_SHOP, headers={VERSION_HEADER: served})
            await _query(shopify, shop=OTHER_SHOP)
            await _query(shopify, shop=OTHER_SHOP)

        warnings = _warnings(caplog)
        assert len(warnings) == 3
        assert [OTHER_SHOP in w for w in warnings] == [False, False, True]
        assert also_served[0] in warnings[1]

    @pytest.mark.parametrize("name", ["x-shopify-api-version", "X-SHOPIFY-API-VERSION", "X-Shopify-Api-Version"])
    async def test_the_header_name_is_matched_in_any_case(self, shopify, network, caplog, served, name):
        _answer(network, shopify, headers={name: served})

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            await _query(shopify)

        [warning] = _warnings(caplog)
        assert served in warning

    async def test_no_warning_when_the_requested_version_answered(self, shopify, network, caplog, requested):
        _answer(network, shopify, headers={VERSION_HEADER: requested})

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            assert await _query(shopify) == DATA

        assert _warnings(caplog) == []

    @pytest.mark.parametrize(
        "headers", [{}, {VERSION_HEADER: ""}, {VERSION_HEADER: "   "}], ids=["absent", "empty", "blank"]
    )
    async def test_no_warning_when_the_header_says_nothing(self, shopify, network, caplog, headers):
        _answer(network, shopify, headers=headers)

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            assert await _query(shopify) == DATA

        assert _warnings(caplog) == []

    async def test_the_mismatch_is_reported_before_a_graphql_error_is_raised(self, shopify, network, caplog, served):
        """A field the served version does not have is exactly what the warning explains."""
        body = {"errors": [{"message": "Field 'bodyHtml' doesn't exist on type 'Product'"}]}
        _answer(network, shopify, headers={VERSION_HEADER: served}, body=body)

        with caplog.at_level(logging.WARNING, logger=LOGGER), pytest.raises(ValueError, match="GraphQL error"):
            await _query(shopify)

        [warning] = _warnings(caplog)
        assert served in warning

    async def test_a_value_shopify_would_not_send_is_quoted_and_cut(self, shopify, network, caplog):
        _answer(network, shopify, headers={VERSION_HEADER: "2026-01\x1b[31m" + "9" * 5000})

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            assert await _query(shopify) == DATA

        [warning] = _warnings(caplog)
        assert "\x1b" not in warning  # quoted, not passed to the log as it came
        assert len(warning) < 600
        [(shop, remembered)] = shopify._api_version_mismatches
        assert shop == SHOP
        assert len(remembered) <= 64

    async def test_the_pairs_remembered_are_bounded(self, shopify, network, caplog, monkeypatch, served, also_served):
        monkeypatch.setattr(shopify, "MAX_API_VERSION_MISMATCHES_REMEMBERED", 2)

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            for version in (served, *also_served, served):
                _answer(network, shopify, headers={VERSION_HEADER: version})
                await _query(shopify)

        assert len(shopify._api_version_mismatches) == 2
        assert len(_warnings(caplog)) == 2

    async def test_the_version_check_works_through_the_public_methods(self, shopify, network, caplog, served):
        """verify_credentials, like every mixin method, goes through _graphql."""
        _answer(network, shopify, headers={VERSION_HEADER: served}, body={"data": {"shop": {"name": "My Store"}}})

        with caplog.at_level(logging.WARNING, logger=LOGGER):
            assert await shopify.ShopifyService().verify_credentials(SHOP, TOKEN) is True

        [warning] = _warnings(caplog)
        assert SHOP in warning


# ──────────────────────────────────────────────
# BUG-356: the call-limit header reaches the tracker
# ──────────────────────────────────────────────


class TestTheCallLimitHeaderReachesTheTracker:
    async def test_a_nearly_full_bucket_is_seen(self, shopify, network):
        _answer(network, shopify, headers={"X-Shopify-Shop-Api-Call-Limit": "39/40"})

        await _query(shopify)

        state = await _module("services.integration.rate_limit").rate_limit_tracker.get_state(SHOP)
        assert (state.remaining, state.limit, state.is_limited) == (1, 40, True)

    async def test_a_bucket_with_room_is_seen(self, shopify, network):
        _answer(network, shopify, headers={"x-shopify-shop-api-call-limit": "5/40"})

        await _query(shopify)

        state = await _module("services.integration.rate_limit").rate_limit_tracker.get_state(SHOP)
        assert (state.remaining, state.limit, state.is_limited) == (35, 40, False)


# ──────────────────────────────────────────────
# BUG-357: a 429 without Retry-After ends
# ──────────────────────────────────────────────


class _Clock:
    """Stands in for the datetime class rate_limit.py uses: now() is what the test says."""

    def __init__(self, start: datetime):
        self.current = start

    def now(self, tz=None):
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


@pytest.fixture
def clock(network, monkeypatch):
    c = _Clock(datetime(2026, 12, 10, 12, 0, tzinfo=UTC))
    monkeypatch.setattr(_module("services.integration.rate_limit"), "datetime", c)
    return c


class TestARateLimitWithoutRetryAfterEnds:
    async def test_the_store_is_limited_for_a_while_then_not(self, shopify, network, clock):
        rate_limit = _module("services.integration.rate_limit")
        _answer(network, shopify, status=429, body={"errors": "Throttled"})

        with pytest.raises(httpx.HTTPStatusError):
            await _query(shopify)

        state = await rate_limit.rate_limit_tracker.get_state(SHOP)
        assert state.should_wait() is True
        assert 0 < state.get_wait_time() <= rate_limit.MAX_WAIT_SECONDS
        clock.advance(rate_limit.MAX_WAIT_SECONDS + 1)
        assert state.should_wait() is False
        assert state.get_wait_time() == 0.0

    async def test_a_usable_retry_after_still_decides(self, shopify, network, clock):
        rate_limit = _module("services.integration.rate_limit")
        _answer(network, shopify, status=429, headers={"Retry-After": "2.0"}, body={"errors": "Throttled"})

        with pytest.raises(httpx.HTTPStatusError):
            await _query(shopify)

        state = await rate_limit.rate_limit_tracker.get_state(SHOP)
        assert state.reset_at == clock.current + timedelta(seconds=2)
