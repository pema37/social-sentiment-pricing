# backend/tests/test_competitor_matching_service.py
"""
Tests for competitor_matching/service.py — main orchestrator for
competitor URL matching with multi-provider search, caching, scoring.

Tests cover:
- CacheEntry (expiry logic)
- CompetitorMatchingService init
- _build_cache_key
- _get_from_cache / _add_to_cache / _evict_oldest_entries
- _normalize_url (deduplication)
- _select_providers
- _aggregate_results (dedup, status, domain exclusion)
- _score_and_filter
- _apply_merchant_preferences
- find_competitors (full orchestration)
- get_available_providers
- clear_cache

Total: ~50 tests
"""

import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# === Import isolation ===
for mod in [
    "db.session",
    "models.competitor",
    "models.competitor_product",
    "models.competitor_price_history",
]:
    if mod not in sys.modules:
        sys.modules[mod] = MagicMock()

import pytest

from services.competitor_matching.providers import BaseSearchProvider
from services.competitor_matching.providers.base import SEARCH_FAILED
from services.competitor_matching.schemas import (
    MatchedProduct,
    MatchSearchRequest,
    MatchSearchResponse,
    MatchStatus,
    ProviderResult,
    SearchProvider,
)
from services.competitor_matching.service import (
    CacheEntry,
    CompetitorMatchingService,
    _bare_host,
)

SERVICE_PATH = "services.competitor_matching.service"


# ============================================================
# Helpers
# ============================================================


def make_product(
    title="Widget Pro",
    url="https://amazon.com/widget",
    price=Decimal("29.99"),
    merchant="Amazon",
    merchant_domain="amazon.com",
    confidence_score=0.8,
):
    return MatchedProduct(
        title=title,
        url=url,
        price=price,
        merchant=merchant,
        merchant_domain=merchant_domain,
        confidence_score=confidence_score,
    )


def make_svc(**kwargs):
    """Create service with mocked dependencies."""
    with patch(f"{SERVICE_PATH}.provider_registry") as mock_reg, patch(f"{SERVICE_PATH}.setup_providers"):
        mock_reg.available_count = 1
        return CompetitorMatchingService(**kwargs)


# ============================================================
# 1. CacheEntry
# ============================================================


class TestCacheEntry:
    def test_not_expired(self):
        entry = CacheEntry(
            response=MagicMock(),
            created_at=datetime.now(UTC),
        )
        assert entry.is_expired(ttl_hours=24) is False

    def test_expired(self):
        entry = CacheEntry(
            response=MagicMock(),
            created_at=datetime.now(UTC) - timedelta(hours=25),
        )
        assert entry.is_expired(ttl_hours=24) is True

    def test_exactly_at_ttl(self):
        entry = CacheEntry(
            response=MagicMock(),
            created_at=datetime.now(UTC) - timedelta(hours=24, seconds=1),
        )
        assert entry.is_expired(ttl_hours=24) is True


# ============================================================
# 2. Init
# ============================================================


class TestCompetitorMatchingServiceInit:
    def test_default_params(self):
        svc = make_svc()
        assert svc.cache_ttl_hours == 24
        assert svc.max_cache_size == 1000
        assert svc.min_confidence == 0.2

    def test_custom_params(self):
        svc = make_svc(cache_ttl_hours=12, max_cache_size=500, min_confidence=0.5)
        assert svc.cache_ttl_hours == 12
        assert svc.max_cache_size == 500
        assert svc.min_confidence == 0.5

    def test_calls_setup_when_no_providers(self):
        with (
            patch(f"{SERVICE_PATH}.provider_registry") as mock_reg,
            patch(f"{SERVICE_PATH}.setup_providers") as mock_setup,
        ):
            mock_reg.available_count = 0
            CompetitorMatchingService()
            mock_setup.assert_called_once()


# ============================================================
# 3. Cache key
# ============================================================


class TestBuildCacheKey:
    def test_deterministic(self):
        svc = make_svc()
        req = MatchSearchRequest(product_name="Widget", keywords=["red"])
        key1 = svc._build_cache_key(req)
        key2 = svc._build_cache_key(req)
        assert key1 == key2

    def test_different_for_different_products(self):
        svc = make_svc()
        req1 = MatchSearchRequest(product_name="Widget A")
        req2 = MatchSearchRequest(product_name="Widget B")
        assert svc._build_cache_key(req1) != svc._build_cache_key(req2)

    def test_keyword_order_independent(self):
        svc = make_svc()
        req1 = MatchSearchRequest(product_name="Widget", keywords=["a", "b"])
        req2 = MatchSearchRequest(product_name="Widget", keywords=["b", "a"])
        assert svc._build_cache_key(req1) == svc._build_cache_key(req2)

    def test_a_search_limited_to_some_providers_has_a_key_of_its_own(self):
        """Price Check searches DuckDuckGo alone: its results must not answer a search with every provider."""
        svc = make_svc()
        every_provider = MatchSearchRequest(product_name="Widget")
        duckduckgo_only = MatchSearchRequest(product_name="Widget", providers=[SearchProvider.DUCKDUCKGO])
        assert svc._build_cache_key(every_provider) != svc._build_cache_key(duckduckgo_only)

    def test_provider_order_independent(self):
        svc = make_svc()
        req1 = MatchSearchRequest(
            product_name="Widget", providers=[SearchProvider.DUCKDUCKGO, SearchProvider.GOOGLE_CUSTOM_SEARCH]
        )
        req2 = MatchSearchRequest(
            product_name="Widget", providers=[SearchProvider.GOOGLE_CUSTOM_SEARCH, SearchProvider.DUCKDUCKGO]
        )
        assert svc._build_cache_key(req1) == svc._build_cache_key(req2)


# ============================================================
# 4. Cache operations
# ============================================================


class TestCacheOperations:
    """_get_from_cache / _add_to_cache are coroutines guarded by _cache_lock (BUG-176)."""

    @pytest.mark.asyncio
    async def test_get_from_empty_cache(self):
        svc = make_svc()
        assert await svc._get_from_cache("nonexistent") is None

    @pytest.mark.asyncio
    async def test_add_and_get(self):
        svc = make_svc()
        response = MatchSearchResponse(status=MatchStatus.SUCCESS)
        await svc._add_to_cache("key1", response)
        result = await svc._get_from_cache("key1")
        assert result is response

    @pytest.mark.asyncio
    async def test_expired_entry_removed(self):
        svc = make_svc(cache_ttl_hours=1)
        response = MatchSearchResponse(status=MatchStatus.SUCCESS)
        svc._cache["key1"] = CacheEntry(
            response=response,
            created_at=datetime.now(UTC) - timedelta(hours=2),
        )
        assert await svc._get_from_cache("key1") is None
        assert "key1" not in svc._cache

    @pytest.mark.asyncio
    async def test_eviction_when_full(self):
        svc = make_svc(max_cache_size=3)
        for i in range(3):
            await svc._add_to_cache(f"key{i}", MatchSearchResponse(status=MatchStatus.SUCCESS))
        assert len(svc._cache) == 3
        # Adding one more evicts the oldest entry, so the cache stays at its limit
        await svc._add_to_cache("key_new", MatchSearchResponse(status=MatchStatus.SUCCESS))
        assert "key_new" in svc._cache
        assert "key0" not in svc._cache
        assert len(svc._cache) == 3

    @pytest.mark.asyncio
    async def test_eviction_frees_a_tenth_of_a_full_cache_under_the_lock(self):
        svc = make_svc(max_cache_size=20)
        for i in range(20):
            await svc._add_to_cache(f"key{i}", MatchSearchResponse(status=MatchStatus.SUCCESS))
        assert len(svc._cache) == 20

        lock_held = []
        evict = svc._evict_oldest_entries

        def spy(count):
            lock_held.append(svc._cache_lock.locked())
            return evict(count)

        svc._evict_oldest_entries = spy
        await svc._add_to_cache("key_new", MatchSearchResponse(status=MatchStatus.SUCCESS))

        assert lock_held == [True]  # BUG-176: eviction runs while the cache lock is held
        assert "key0" not in svc._cache  # the two oldest entries went
        assert "key1" not in svc._cache
        assert "key2" in svc._cache
        assert "key_new" in svc._cache
        assert len(svc._cache) == 19

    @pytest.mark.asyncio
    async def test_no_eviction_below_the_limit(self):
        svc = make_svc(max_cache_size=3)
        await svc._add_to_cache("key0", MatchSearchResponse(status=MatchStatus.SUCCESS))
        await svc._add_to_cache("key1", MatchSearchResponse(status=MatchStatus.SUCCESS))
        assert set(svc._cache) == {"key0", "key1"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("max_cache_size", [0, -1])
    async def test_a_limit_below_one_switches_the_cache_off(self, max_cache_size):
        svc = make_svc(max_cache_size=max_cache_size)
        for i in range(3):
            await svc._add_to_cache(f"key{i}", MatchSearchResponse(status=MatchStatus.SUCCESS))
        assert svc._cache == {}

    @pytest.mark.asyncio
    async def test_clear_cache(self):
        svc = make_svc()
        await svc._add_to_cache("k1", MatchSearchResponse(status=MatchStatus.SUCCESS))
        await svc._add_to_cache("k2", MatchSearchResponse(status=MatchStatus.SUCCESS))
        count = svc.clear_cache()
        assert count == 2
        assert len(svc._cache) == 0


# ============================================================
# 5. _normalize_url
# ============================================================


class TestNormalizeUrl:
    def setup_method(self):
        self.svc = make_svc()

    def test_lowercase(self):
        assert "amazon.com" in self.svc._normalize_url("https://AMAZON.COM/Product")

    def test_remove_trailing_slash(self):
        result = self.svc._normalize_url("https://example.com/product/")
        assert not result.endswith("/")

    def test_empty_url(self):
        assert self.svc._normalize_url("") == ""

    def test_removes_utm_params(self):
        result = self.svc._normalize_url("https://example.com/product?utm_source=google&color=red")
        assert "utm_source" not in result

    def test_preserves_path(self):
        result = self.svc._normalize_url("https://example.com/products/widget-pro")
        assert "products/widget-pro" in result


# ============================================================
# 6. _select_providers
# ============================================================


class TestSelectProviders:
    def test_returns_requested_providers(self):
        svc = make_svc()
        mock_provider = MagicMock()
        mock_provider.is_available.return_value = True
        with patch(f"{SERVICE_PATH}.provider_registry") as mock_reg:
            mock_reg.get.return_value = mock_provider
            result = svc._select_providers([SearchProvider.DUCKDUCKGO])
        assert len(result) == 1

    def test_skips_unavailable_requested(self):
        svc = make_svc()
        mock_provider = MagicMock()
        mock_provider.is_available.return_value = False
        with patch(f"{SERVICE_PATH}.provider_registry") as mock_reg:
            mock_reg.get.return_value = mock_provider
            result = svc._select_providers([SearchProvider.DUCKDUCKGO])
        assert len(result) == 0

    def test_uses_all_available_when_none_requested(self):
        svc = make_svc()
        mock_providers = [MagicMock(), MagicMock()]
        with patch(f"{SERVICE_PATH}.provider_registry") as mock_reg:
            mock_reg.get_available.return_value = mock_providers
            result = svc._select_providers(None)
        assert len(result) == 2


# ============================================================
# 7. _aggregate_results
# ============================================================


class TestAggregateResults:
    def setup_method(self):
        self.svc = make_svc()

    def test_success_status(self):
        results = [
            ProviderResult(
                provider=SearchProvider.DUCKDUCKGO,
                success=True,
                products=[make_product()],
            )
        ]
        req = MatchSearchRequest(product_name="Widget")
        resp = self.svc._aggregate_results(results, req)
        assert resp.status == MatchStatus.SUCCESS

    def test_partial_status_when_some_fail(self):
        results = [
            ProviderResult(provider=SearchProvider.DUCKDUCKGO, success=True, products=[make_product()]),
            ProviderResult(provider=SearchProvider.SERPAPI_GOOGLE_SHOPPING, success=False, error="API error"),
        ]
        req = MatchSearchRequest(product_name="Widget")
        resp = self.svc._aggregate_results(results, req)
        assert resp.status == MatchStatus.PARTIAL

    def test_failed_status_when_all_fail(self):
        results = [
            ProviderResult(provider=SearchProvider.DUCKDUCKGO, success=False, error="err"),
        ]
        req = MatchSearchRequest(product_name="Widget")
        resp = self.svc._aggregate_results(results, req)
        assert resp.status == MatchStatus.FAILED

    def test_deduplicates_by_url(self):
        p1 = make_product(url="https://amazon.com/widget")
        p2 = make_product(url="https://amazon.com/widget", merchant="Amazon2")
        results = [
            ProviderResult(provider=SearchProvider.DUCKDUCKGO, success=True, products=[p1]),
            ProviderResult(provider=SearchProvider.SERPAPI_GOOGLE_SHOPPING, success=True, products=[p2]),
        ]
        req = MatchSearchRequest(product_name="Widget")
        resp = self.svc._aggregate_results(results, req)
        assert len(resp.products) == 1

    def test_excludes_domains(self):
        p1 = make_product(merchant_domain="mystore.com")
        p2 = make_product(url="https://amazon.com/w", merchant_domain="amazon.com")
        results = [
            ProviderResult(
                provider=SearchProvider.DUCKDUCKGO,
                success=True,
                products=[p1, p2],
            )
        ]
        req = MatchSearchRequest(product_name="Widget", exclude_domains=["mystore.com"])
        resp = self.svc._aggregate_results(results, req)
        assert len(resp.products) == 1
        assert resp.products[0].merchant_domain == "amazon.com"


class TestDomainExclusion:
    """
    An excluded domain drops itself and its subdomains, never a domain that merely contains
    its text: the substring test let a store at mart.com drop every Walmart and Kmart result.
    """

    def kept(self, domains: list[str], exclude: list[str]) -> list[str]:
        products = [make_product(url=f"https://{i}.example/p", merchant_domain=d) for i, d in enumerate(domains)]
        results = [ProviderResult(provider=SearchProvider.DUCKDUCKGO, success=True, products=products)]
        request = MatchSearchRequest(product_name="Widget", exclude_domains=exclude)
        return [p.merchant_domain for p in make_svc()._aggregate_results(results, request).products]

    def test_the_domain_and_its_subdomains_are_excluded_not_a_domain_containing_its_text(self):
        domains = ["mart.com", "shop.mart.com", "a.b.mart.com", "walmart.com", "kmart.com", "mart.com.example"]
        assert self.kept(domains, ["mart.com"]) == ["walmart.com", "kmart.com", "mart.com.example"]

    @pytest.mark.parametrize(
        ("excluded", "retailer"),
        [
            ("on.com", "amazon.com"),
            ("bay.com", "ebay.com"),
            ("depot.com", "homedepot.com"),
            ("depot.com", "officedepot.com"),
            ("buy.com", "bestbuy.com"),
            ("fair.com", "wayfair.com"),
        ],
    )
    def test_a_short_domain_keeps_the_retailers_whose_names_end_with_it(self, excluded, retailer):
        assert self.kept([retailer, excluded], [excluded]) == [retailer]

    @pytest.mark.parametrize(
        "excluded",
        [
            "shop.example",
            "SHOP.Example.",
            "www.shop.example",
            "https://www.shop.example/",
            "shop.example:443",
            " shop.example ",
        ],
    )
    @pytest.mark.parametrize(
        "domain", ["shop.example", "Shop.Example.", "www.shop.example", "user@shop.example:8443", "a.shop.example"]
    )
    def test_case_a_trailing_dot_www_a_port_or_a_user_part_make_no_difference(self, excluded, domain):
        assert self.kept([domain, "rival.example"], [excluded]) == ["rival.example"]

    def test_an_international_domain_is_excluded_however_it_is_spelled(self):
        assert self.kept(["münchen.example", "xn--mnchen-3ya.example", "rival.example"], ["münchen.example"]) == [
            "rival.example"
        ]
        assert self.kept(["münchen.example", "rival.example"], ["xn--mnchen-3ya.example"]) == ["rival.example"]

    def test_an_empty_exclusion_excludes_nothing(self):
        """The substring test excluded everything for "" (it is in every domain)."""
        assert self.kept(["amazon.com", "walmart.com"], ["", "  "]) == ["amazon.com", "walmart.com"]

    def test_a_product_without_a_domain_is_kept(self):
        assert self.kept(["", "mart.com"], ["mart.com"]) == [""]


class TestIpLiterals:
    """
    A store at an IP address: an unbracketed IPv6 literal (the scanned store's own host, as
    urlsplit reports it) was read as a host and a port, split at its first ":", so
    "2606:4700::6810:84e5" excluded "2606" (and anything ending ".2606"), never the store's
    own listings. IP literals are now compared as addresses, whichever way they are spelled.
    """

    @pytest.mark.parametrize(
        ("domain", "bare"),
        [
            ("2606:4700::6810:84e5", "2606:4700::6810:84e5"),  # unbracketed IPv6
            ("2606:4700:0:0:0:0:6810:84E5", "2606:4700::6810:84e5"),  # unbracketed, written out in full
            ("[2606:4700::6810:84e5]", "2606:4700::6810:84e5"),  # bracketed
            ("[2606:4700:0::6810:84E5]:8443", "2606:4700::6810:84e5"),  # bracketed, with a port
            ("user@[2606:4700::6810:84e5]:8443", "2606:4700::6810:84e5"),
            ("user@2606:4700::6810:84e5", "2606:4700::6810:84e5"),
            ("https://[2606:4700:0:0::6810:84e5]:8443/p?q=1", "2606:4700::6810:84e5"),
            (" [::1] ", "::1"),
            ("93.184.216.34", "93.184.216.34"),
            ("93.184.216.34:8080", "93.184.216.34"),  # IPv4 with a port
            ("93.184.216.34.", "93.184.216.34"),
            ("https://user@93.184.216.34:8443/p", "93.184.216.34"),
        ],
    )
    def test_an_ip_literal_is_its_address(self, domain, bare):
        assert _bare_host(domain) == bare

    @pytest.mark.parametrize("domain", ["[2606:4700::6810:84e5", "[not-an-address]", "[]:80", "["])
    def test_a_malformed_bracket_names_no_host(self, domain):
        assert _bare_host(domain) == ""

    def kept(self, domains: list[str], exclude: list[str]) -> list[str]:
        return TestDomainExclusion().kept(domains, exclude)

    @pytest.mark.parametrize(
        "excluded",
        ["2606:4700::6810:84e5", "[2606:4700::6810:84e5]", "2606:4700:0:0:0:0:6810:84E5", "[2606:4700::6810:84e5]:443"],
    )
    @pytest.mark.parametrize(
        "domain", ["[2606:4700::6810:84e5]", "[2606:4700:0::6810:84e5]:8443", "user@[2606:4700::6810:84E5]"]
    )
    def test_an_ipv6_stores_own_listings_are_excluded(self, excluded, domain):
        assert self.kept([domain, "rival.example"], [excluded]) == ["rival.example"]

    def test_an_ipv6_exclusion_excludes_no_name_that_shares_its_first_group(self):
        """The old reading excluded "2606" and every subdomain of it."""
        assert self.kept(["2606", "x.2606", "[2606:4700::1]", "rival.example"], ["2606:4700::6810:84e5"]) == [
            "2606",
            "x.2606",
            "[2606:4700::1]",
            "rival.example",
        ]

    def test_an_ipv4_store_with_a_port_is_excluded(self):
        assert self.kept(["93.184.216.34:8080", "93.184.216.35", "rival.example"], ["93.184.216.34"]) == [
            "93.184.216.35",
            "rival.example",
        ]

    def test_the_own_domain_of_an_ipv6_store_excludes_its_listings(self):
        """The orchestrator's own domain for a store at an IPv6 address is the unbracketed address."""
        from services.audit.audit_orchestrator import _own_domain

        own = _own_domain("https://[2606:4700::6810:84e5]/collections/all")
        assert self.kept(["[2606:4700::6810:84e5]", "rival.example"], [own]) == ["rival.example"]


# ============================================================
# 8. _score_and_filter
# ============================================================


class TestScoreAndFilter:
    def test_filters_below_min_confidence(self):
        svc = make_svc()
        products = [
            make_product(confidence_score=0.8),
            make_product(url="https://other.com", confidence_score=0.1),
        ]
        # Mock scorer to set specific scores
        svc.scorer.calculate_batch = MagicMock(return_value=products)

        req = MatchSearchRequest(product_name="Widget", min_confidence=0.5)
        result = svc._score_and_filter(products, req)
        assert len(result) == 1
        assert result[0].confidence_score == 0.8

    def test_sorted_by_confidence_desc(self):
        svc = make_svc()
        products = [
            make_product(confidence_score=0.5),
            make_product(url="https://other.com", confidence_score=0.9),
        ]
        svc.scorer.calculate_batch = MagicMock(return_value=products)

        req = MatchSearchRequest(product_name="Widget", min_confidence=0.0)
        result = svc._score_and_filter(products, req)
        assert result[0].confidence_score == 0.9


# ============================================================
# 9. _apply_merchant_preferences
# ============================================================


class TestApplyMerchantPreferences:
    def setup_method(self):
        self.svc = make_svc()

    def test_preferred_first(self):
        products = [
            make_product(merchant="BestBuy", merchant_domain="bestbuy.com", confidence_score=0.9),
            make_product(
                url="https://amazon.com/x", merchant="Amazon", merchant_domain="amazon.com", confidence_score=0.8
            ),
        ]
        result = self.svc._apply_merchant_preferences(products, ["Amazon"])
        assert result[0].merchant == "Amazon"

    def test_preserves_confidence_order_within_tier(self):
        products = [
            make_product(merchant="Amazon", merchant_domain="amazon.com", confidence_score=0.7),
            make_product(
                url="https://amazon.com/x2", merchant="Amazon US", merchant_domain="amazon.com", confidence_score=0.9
            ),
        ]
        result = self.svc._apply_merchant_preferences(products, ["Amazon"])
        assert result[0].confidence_score >= result[1].confidence_score


# ============================================================
# 10. find_competitors (orchestration)
# ============================================================


class TestFindCompetitors:
    @pytest.mark.asyncio
    async def test_returns_cached_result(self):
        svc = make_svc()
        cached_resp = MatchSearchResponse(
            status=MatchStatus.SUCCESS,
            products=[make_product()],
        )
        svc._get_from_cache = AsyncMock(return_value=cached_resp)

        result = await svc.find_competitors("Widget", use_cache=True)
        svc._get_from_cache.assert_awaited_once()
        assert result.cached is True
        assert len(result.products) == 1

    @pytest.mark.asyncio
    async def test_no_providers_returns_failed(self):
        svc = make_svc()
        svc._get_from_cache = AsyncMock(return_value=None)
        svc._select_providers = MagicMock(return_value=[])

        result = await svc.find_competitors("Widget")
        assert result.status == MatchStatus.FAILED
        assert "No search providers" in result.error

    @pytest.mark.asyncio
    async def test_successful_search(self):
        svc = make_svc()
        svc._get_from_cache = AsyncMock(return_value=None)

        mock_provider = MagicMock()
        mock_provider.provider_name = SearchProvider.DUCKDUCKGO
        svc._select_providers = MagicMock(return_value=[mock_provider])

        provider_result = ProviderResult(
            provider=SearchProvider.DUCKDUCKGO,
            success=True,
            products=[make_product()],
        )
        svc._search_all_providers = AsyncMock(return_value=[provider_result])
        svc.scorer.calculate_batch = MagicMock(side_effect=lambda products, **kw: products)

        result = await svc.find_competitors("Widget")
        assert result.status == MatchStatus.SUCCESS

    @pytest.mark.asyncio
    async def test_limits_max_results(self):
        svc = make_svc()
        svc._get_from_cache = AsyncMock(return_value=None)

        mock_provider = MagicMock()
        mock_provider.provider_name = SearchProvider.DUCKDUCKGO
        svc._select_providers = MagicMock(return_value=[mock_provider])

        products = [make_product(url=f"https://example.com/{i}", confidence_score=0.8) for i in range(20)]
        provider_result = ProviderResult(
            provider=SearchProvider.DUCKDUCKGO,
            success=True,
            products=products,
        )
        svc._search_all_providers = AsyncMock(return_value=[provider_result])
        svc.scorer.calculate_batch = MagicMock(side_effect=lambda products, **kw: products)

        result = await svc.find_competitors("Widget", max_results=5)
        assert len(result.products) <= 5

    @pytest.mark.asyncio
    async def test_skips_cache_when_disabled(self):
        svc = make_svc()
        svc._get_from_cache = AsyncMock(return_value=None)
        svc._add_to_cache = AsyncMock()
        svc._select_providers = MagicMock(return_value=[])

        await svc.find_competitors("Widget", use_cache=False)
        svc._get_from_cache.assert_not_called()


class _Unconfigured(BaseSearchProvider):
    """A provider that bills by the query, without its API key: never available, never blocked."""

    requires_api_key = True

    def __init__(self, name: SearchProvider):
        self._name = name

    @property
    def provider_name(self) -> SearchProvider:
        return self._name

    def is_available(self) -> bool:
        return False

    async def _search(self, query, max_results, **kwargs):
        raise AssertionError("an unavailable provider is never searched")


class TestWhenNoProviderCanSearch:
    """
    After DuckDuckGo refuses a search, the provider sends nothing for its cooldown (five
    minutes) and is not available meanwhile. Without a paid provider, a merchant's search
    then had no provider at all: it failed with providers_failed empty (the route passes
    no `error` on), and the merchants' page said "No results found", as if the product had
    no competitors. providers_failed now says which provider is refusing searches.
    """

    REFUSING = "duckduckgo: refusing searches for a few minutes (rate limited)"

    @pytest.fixture
    def registry(self, monkeypatch):
        """The registry the service reads: DuckDuckGo cooling down after a refusal, the paid providers without keys."""
        from services.competitor_matching.providers import DuckDuckGoProvider, ProviderRegistry

        registry = ProviderRegistry()
        duckduckgo = DuckDuckGoProvider(delay_between_requests=0)
        duckduckgo._blocked_until = time.monotonic() + DuckDuckGoProvider.BLOCK_COOLDOWN_SECONDS
        registry.register(duckduckgo)
        registry.register(_Unconfigured(SearchProvider.SERPAPI_GOOGLE_SHOPPING))
        registry.register(_Unconfigured(SearchProvider.GOOGLE_CUSTOM_SEARCH))
        monkeypatch.setattr(f"{SERVICE_PATH}.provider_registry", registry)
        return SimpleNamespace(registry=registry, duckduckgo=duckduckgo)

    @pytest.mark.asyncio
    async def test_a_search_while_duckduckgo_cools_down_says_why_it_failed(self, registry):
        response = await make_svc().find_competitors("Widget Pro")

        assert response.status == MatchStatus.FAILED
        assert response.success is False
        assert response.products == []
        assert response.providers_failed == [self.REFUSING]
        assert response.error == "No search providers available"

    @pytest.mark.asyncio
    async def test_so_does_a_search_limited_to_duckduckgo(self, registry):
        response = await make_svc().find_competitors("Widget Pro", providers=[SearchProvider.DUCKDUCKGO])

        assert (response.status, response.providers_failed) == (MatchStatus.FAILED, [self.REFUSING])

    @pytest.mark.asyncio
    async def test_a_provider_not_asked_for_is_not_named(self, registry):
        response = await make_svc().find_competitors("Widget Pro", providers=[SearchProvider.SERPAPI_GOOGLE_SHOPPING])

        assert (response.status, response.providers_failed) == (MatchStatus.FAILED, [])

    @pytest.mark.asyncio
    async def test_once_the_cooldown_is_over_nothing_is_said_to_refuse(self, registry, monkeypatch):
        """No provider at all (none registered as available) and none refusing: nothing to name."""
        monkeypatch.setattr(registry.duckduckgo, "_blocked_until", float("-inf"))
        monkeypatch.setattr(registry.duckduckgo, "is_available", lambda: False)

        response = await make_svc().find_competitors("Widget Pro")

        assert (response.status, response.providers_failed) == (MatchStatus.FAILED, [])

    @pytest.mark.asyncio
    async def test_the_failure_is_not_cached(self, registry):
        svc = make_svc()

        await svc.find_competitors("Widget Pro")

        assert svc._cache == {}


class TestWhatIsCached:
    """
    An answer that found something is kept; an empty one is not. Empty, it is as often a
    provider that answered without results (DuckDuckGo throttling, a changed page) as a
    product without competitors, and it answered every repeat for 24 h with nothing.
    """

    def service_with(self, *answers: ProviderResult):
        svc = make_svc()
        provider = MagicMock()
        provider.provider_name = SearchProvider.DUCKDUCKGO
        provider.search = AsyncMock(side_effect=list(answers))
        svc._select_providers = MagicMock(return_value=[provider])
        svc.scorer.calculate_batch = MagicMock(side_effect=lambda products, **kw: products)
        return svc, provider

    @pytest.mark.asyncio
    async def test_an_empty_answer_is_not_cached(self):
        empty = ProviderResult(provider=SearchProvider.DUCKDUCKGO, success=True, products=[])
        svc, provider = self.service_with(empty, empty)

        first = await svc.find_competitors("Widget")
        second = await svc.find_competitors("Widget")

        assert (first.status, first.products) == (MatchStatus.SUCCESS, [])
        assert second.cached is False
        assert provider.search.await_count == 2  # asked again
        assert svc._cache == {}

    @pytest.mark.asyncio
    async def test_an_answer_with_products_is_cached(self):
        svc, provider = self.service_with(
            ProviderResult(provider=SearchProvider.DUCKDUCKGO, success=True, products=[make_product()])
        )

        first = await svc.find_competitors("Widget")
        second = await svc.find_competitors("Widget")

        assert provider.search.await_count == 1
        assert second.cached is True
        assert [p.url for p in second.products] == [p.url for p in first.products] == ["https://amazon.com/widget"]

    @pytest.mark.asyncio
    async def test_an_answer_whose_products_were_all_excluded_is_not_cached(self):
        svc, provider = self.service_with(
            *[ProviderResult(provider=SearchProvider.DUCKDUCKGO, success=True, products=[make_product()])] * 2
        )

        await svc.find_competitors("Widget", exclude_domains=["amazon.com"])
        await svc.find_competitors("Widget", exclude_domains=["amazon.com"])

        assert provider.search.await_count == 2
        assert svc._cache == {}

    @pytest.mark.asyncio
    async def test_a_failed_answer_is_not_cached(self):
        failed = ProviderResult(
            provider=SearchProvider.DUCKDUCKGO, success=False, rate_limited=True, error="Blocked by DuckDuckGo"
        )
        svc, provider = self.service_with(failed, failed)

        first = await svc.find_competitors("Widget")
        await svc.find_competitors("Widget")

        assert first.status == MatchStatus.FAILED
        assert provider.search.await_count == 2
        assert svc._cache == {}


# ============================================================
# 11. get_available_providers
# ============================================================


class TestGetAvailableProviders:
    def test_returns_provider_info(self):
        svc = make_svc()
        mock_provider = MagicMock()
        mock_provider.provider_name = SearchProvider.DUCKDUCKGO
        mock_provider.is_available.return_value = True
        mock_provider.requires_api_key = False
        mock_provider.cost_per_request = 0

        with patch(f"{SERVICE_PATH}.provider_registry") as mock_reg:
            mock_reg.get_all.return_value = [mock_provider]
            result = svc.get_available_providers()

        assert len(result) == 1
        assert result[0]["name"] == "duckduckgo"
        assert result[0]["available"] is True


# ============================================================
# 12. _search_all_providers
# ============================================================


class TestSearchAllProviders:
    @pytest.mark.asyncio
    async def test_handles_provider_exception(self, caplog):
        svc = make_svc()
        mock_provider = MagicMock()
        mock_provider.provider_name = SearchProvider.DUCKDUCKGO
        mock_provider.search = AsyncMock(side_effect=Exception("API down"))

        results = await svc._search_all_providers(
            MatchSearchRequest(product_name="Widget"),
            [mock_provider],
        )
        assert len(results) == 1
        assert results[0].success is False
        # A fixed text, never the exception's: `error` reaches the page through providers_failed (R10-F).
        assert results[0].error == SEARCH_FAILED
        assert "API down" not in caplog.text

    @pytest.mark.asyncio
    async def test_concurrent_execution(self):
        svc = make_svc()
        mock_p1 = MagicMock()
        mock_p1.provider_name = SearchProvider.DUCKDUCKGO
        mock_p1.search = AsyncMock(
            return_value=ProviderResult(
                provider=SearchProvider.DUCKDUCKGO,
                success=True,
            )
        )
        mock_p2 = MagicMock()
        mock_p2.provider_name = SearchProvider.SERPAPI_GOOGLE_SHOPPING
        mock_p2.search = AsyncMock(
            return_value=ProviderResult(
                provider=SearchProvider.SERPAPI_GOOGLE_SHOPPING,
                success=True,
            )
        )

        results = await svc._search_all_providers(
            MatchSearchRequest(product_name="Widget"),
            [mock_p1, mock_p2],
        )
        assert len(results) == 2
        assert all(r.success for r in results)
