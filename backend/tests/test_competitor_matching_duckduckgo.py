# backend/tests/test_competitor_matching_duckduckgo.py
"""
Tests for competitor_matching/providers/duckduckgo.py

Covers:
- Provider properties (name, api_key, rate_limit, cost, is_available)
- _extract_real_url (DDG redirect parsing)
- _parse_html_results (HTML → MatchedProduct list)
- _search (httpx mocking, error handling)
- get_usage_stats

Total: ~25 tests
"""

import sys
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

for mod in ["db.session"]:
    if mod not in sys.modules:
        sys.modules[mod] = MagicMock()

import pytest

from services.competitor_matching.providers.duckduckgo import DuckDuckGoProvider
from services.competitor_matching.schemas import SearchProvider

# ============================================================
# 1. Provider Properties
# ============================================================


class TestDuckDuckGoProperties:
    def test_provider_name(self):
        p = DuckDuckGoProvider()
        assert p.provider_name == SearchProvider.DUCKDUCKGO

    def test_no_api_key_required(self):
        p = DuckDuckGoProvider()
        assert p.requires_api_key is False

    def test_rate_limit(self):
        p = DuckDuckGoProvider()
        assert p.rate_limit_per_minute == 30

    def test_free_cost(self):
        p = DuckDuckGoProvider()
        assert p.cost_per_request == 0.0

    def test_always_available(self):
        p = DuckDuckGoProvider()
        assert p.is_available() is True

    def test_not_available_while_duckduckgo_refuses_searches(self):
        """For BLOCK_COOLDOWN_SECONDS after a refusal (tests/test_duckduckgo_provider_pinning.py, TestThrottling)."""
        p = DuckDuckGoProvider()
        p._block("Blocked by DuckDuckGo (try again later)")
        assert (p.is_available(), p.is_blocked()) == (False, True)

    def test_custom_timeout(self):
        p = DuckDuckGoProvider(timeout=10.0)
        assert p.timeout == 10.0

    def test_use_lite(self):
        p = DuckDuckGoProvider(use_lite=True)
        assert p.use_lite is True


# ============================================================
# 2. _extract_real_url
# ============================================================


class TestExtractRealUrl:
    def setup_method(self):
        self.p = DuckDuckGoProvider()

    def test_clean_https_url(self):
        url = "https://www.amazon.com/dp/B09V3KXJPB"
        assert self.p._extract_real_url(url) == url

    def test_clean_http_url(self):
        url = "http://example.com/product"
        assert self.p._extract_real_url(url) == url

    def test_ddg_redirect_double_slash(self):
        href = "//duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.amazon.com%2Fdp%2FB09V3"
        result = self.p._extract_real_url(href)
        assert result is not None
        assert "amazon.com" in result

    def test_ddg_redirect_single_slash(self):
        href = "/l/?uddg=https%3A%2F%2Fwww.walmart.com%2Fproduct"
        result = self.p._extract_real_url(href)
        assert result is not None
        assert "walmart.com" in result

    def test_empty_href(self):
        assert self.p._extract_real_url("") is None

    def test_none_href(self):
        assert self.p._extract_real_url(None) is None

    def test_relative_url_skipped(self):
        assert self.p._extract_real_url("/some/path") is None

    def test_garbage_url(self):
        assert self.p._extract_real_url("javascript:void(0)") is None

    @pytest.mark.parametrize(
        "target",
        [
            "javascript%3Aalert(document.cookie)",
            "JaVaScRiPt%3Aalert(1)",
            "data%3Atext%2Fhtml%3Bbase64%2CPHNjcmlwdD4%3D",
            "vbscript%3Amsgbox(1)",
            "%2F%2Fevil.example%2Fno-scheme",
            "https%3A%2F%2F",  # no host
        ],
    )
    def test_a_redirect_to_anything_but_a_web_url_is_dropped(self, target):
        """The uddg parameter can carry any text; the links of matched products are http(s) only (2026-12-10)."""
        assert self.p._extract_real_url(f"//duckduckgo.com/l/?uddg={target}") is None

    def test_a_clean_url_without_a_host_is_dropped(self):
        assert self.p._extract_real_url("https:///no-host") is None

    # The target in the uddg parameter is percent-encoded once, and parse_qs decodes it: it
    # was decoded a second time, so each %25XX of the real URL became a raw character.

    def test_the_target_is_decoded_once(self):
        href = "//duckduckgo.com/l/?uddg=https%3A%2F%2Frival.example%2Fblue%2520widget&rut=0123abcd"
        assert self.p._extract_real_url(href) == "https://rival.example/blue%20widget"

    @pytest.mark.parametrize(
        ("encoded", "kept"),
        [
            # was '"><svg/onload=alert(1)>'
            ("%2522%253E%253Csvg%2Fonload%3Dalert(1)%253E", "%22%3E%3Csvg/onload=alert(1)%3E"),
            ("%250A", "%0A"),  # was a line break
            ("%2500", "%00"),  # was a NUL
        ],
    )
    def test_an_escape_in_the_real_url_stays_an_escape(self, encoded, kept):
        href = f"//duckduckgo.com/l/?uddg=https%3A%2F%2Frival.example%2Fp{encoded}"
        assert self.p._extract_real_url(href) == f"https://rival.example/p{kept}"

    @pytest.mark.parametrize(
        "target",
        [
            "https%3A%2F%2Famazon.com%40evil.example%2F",  # a user part: amazon.com to a reader, evil.example to a browser
            "https%3A%2F%2Fuser%3Apass%40rival.example%2F",
            "https%3A%2F%2Frival.example%5C%40evil.example%2F",  # a backslash, which a browser reads as "/"
            "https%3A%2F%2Frival.example%2Fa%20b",  # a space
            "https%3A%2F%2Frival.example%2Fa%0Ab",  # a line break
            "https%3A%2F%2Frival.example%2Fa%C2%85b",  # a C1 control (NEL)
            "https%3A%2F%2Frival.example%3Ax%2F",  # a port that is not a number
        ],
    )
    def test_a_target_a_browser_could_read_another_way_is_dropped(self, target):
        assert self.p._extract_real_url(f"//duckduckgo.com/l/?uddg={target}") is None

    @pytest.mark.parametrize(
        "href",
        [
            "https://rival.example/a b",
            "https://rival.example/a\\b",
            "https://amazon.com@evil.example/",
            "https://rival.example/a\x00b",
            "https://rival.example/a\x7fb",
            "https://rival.example:99999/",
        ],
    )
    def test_a_clean_url_a_browser_could_read_another_way_is_dropped(self, href):
        assert self.p._extract_real_url(href) is None

    @pytest.mark.parametrize(
        "href",
        [
            "https://rival.example/products/blue-widget?variant=1#reviews",
            "http://rival.example:8080/p/1",
            "https://xn--mnchen-3ya.example/p",
            "https://münchen.example/p",
            "https://[2001:db8::1]/p",
        ],
    )
    def test_a_plain_web_url_is_kept(self, href):
        assert self.p._extract_real_url(href) == href


# ============================================================
# 3. _search with mocked httpx
# ============================================================


class TestDuckDuckGoSearch:
    @pytest.mark.asyncio
    async def test_successful_search(self):
        p = DuckDuckGoProvider(delay_between_requests=0)
        p._last_request_time = 0

        html = """
        <div class="result">
            <a class="result__a" href="https://www.amazon.com/widget">Widget Pro</a>
            <div class="result__snippet">Only $49.99 - Great product</div>
        </div>
        """
        mock_response = MagicMock()
        mock_response.status_code = 200  # a 202 is DuckDuckGo's challenge page, a failed search
        mock_response.text = html
        mock_response.raise_for_status = MagicMock()

        with patch("services.competitor_matching.providers.duckduckgo.httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.post = AsyncMock(return_value=mock_response)
            mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
            mock_instance.__aexit__ = AsyncMock(return_value=False)
            mock_client.return_value = mock_instance

            result = await p._search("Widget Pro", max_results=5)

        assert result.success is True

    @pytest.mark.parametrize(
        ("snippet", "price", "currency"),
        [
            ("Now €29.99, free shipping", "29.99", "EUR"),
            ("Only $49.99 - Great widget", "49.99", ""),  # whose dollars, it does not say (BUG-625)
            ("Widget, 6 Ft, $8.99", "8.99", ""),
            ("A great widget", None, ""),
        ],
    )
    def test_the_currency_is_the_one_the_snippet_names(self, snippet, price, currency):
        page = (
            '<div class="result"><a class="result__a" href="https://shop.example/widget">Widget</a>'
            f'<div class="result__snippet">{snippet}</div></div>'
        )
        [product] = DuckDuckGoProvider()._parse_html_results(page, 10)
        assert (product.price, product.currency) == (price and Decimal(price), currency)

    @pytest.mark.asyncio
    async def test_timeout_error(self):
        import httpx as httpx_mod

        p = DuckDuckGoProvider(delay_between_requests=0)
        p._last_request_time = 0

        with patch("services.competitor_matching.providers.duckduckgo.httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.post = AsyncMock(side_effect=httpx_mod.TimeoutException("timeout"))
            mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
            mock_instance.__aexit__ = AsyncMock(return_value=False)
            mock_client.return_value = mock_instance

            result = await p._search("Widget", max_results=5)

        assert result.success is False
        assert "timeout" in result.error.lower()

    @pytest.mark.asyncio
    async def test_generic_exception(self):
        p = DuckDuckGoProvider(delay_between_requests=0)
        p._last_request_time = 0

        with patch("services.competitor_matching.providers.duckduckgo.httpx.AsyncClient") as mock_client:
            mock_instance = AsyncMock()
            mock_instance.post = AsyncMock(side_effect=RuntimeError("network down"))
            mock_instance.__aenter__ = AsyncMock(return_value=mock_instance)
            mock_instance.__aexit__ = AsyncMock(return_value=False)
            mock_client.return_value = mock_instance

            result = await p._search("Widget", max_results=5)

        assert result.success is False
        assert result.error == "Search failed"  # was the error's text ("network down"), 2026-12-21


# ============================================================
# 4. get_usage_stats
# ============================================================


class TestGetUsageStats:
    def test_returns_dict(self):
        p = DuckDuckGoProvider()
        stats = p.get_usage_stats()
        assert stats["provider"] == "duckduckgo"
        assert stats["requires_api_key"] is False
        assert stats["cost"] == "Free"
