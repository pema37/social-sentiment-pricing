# backend/services/competitor_matching/providers/duckduckgo.py

"""
DuckDuckGo Search Provider

Free fallback provider that requires no API key.
Uses DuckDuckGo's HTML interface to scrape results.

Pros:
- Completely free
- No API key required
- No published rate limit (but see "Throttling" below)
- Privacy-focused

Cons:
- Less reliable than paid APIs
- No structured product data
- Price extraction is best-effort
- May break if DDG changes HTML structure

Use this as a fallback when paid providers are unavailable.

SECURITY (2026-12-10): the search followed redirects (follow_redirects=True) on a plain
httpx client, so whatever Location an answer named was fetched, an internal address
included. That client now sends on core.safe_fetch.PinnedTransport, to DuckDuckGo's own
two hosts only (HOSTS): the host is looked up once, refused unless every address is
public, and the request goes to one of those addresses. Redirects are not followed: the
search is a POST to a fixed URL whose results come in that URL's own 200 answer, so a
redirect is no results page; it counts as a failed search ("HTTP 302: redirect not
followed"), like any other answer that is not 2xx.

Throttling (FIXED 2026-12-10): DuckDuckGo refuses a server that searches too often (a 403
or 429, or its "are you a human" challenge page, sent as a 202 or a 200), and then every
search from that address fails, the merchants' and the public Price Check's alike: the
registry holds one instance of this provider for the whole process. So:
  * requests are at least `delay` seconds apart, requests made at the same moment
    included: one asyncio.Lock (one per event loop) is held across the wait and the time
    stamp (time.monotonic()). Before, concurrent callers all read the same last-request
    time, slept the same wait and then sent together;
  * a refusal is a failed search (rate_limited=True), never an empty list of results (the
    challenge page has no result markup, and an empty answer was cached as a success),
    and nothing at all is sent for BLOCK_COOLDOWN_SECONDS afterwards: is_available() is
    False meanwhile, so the matching service does not pick this provider;
  * the target of a result link (the `uddg` parameter, which parse_qs has decoded) is no
    longer decoded a second time (every %25XX of a real URL became a raw space, quote,
    "<" or control character), and a link is kept only without a control character, a
    space, a backslash or a user part (_is_web_url).
"""

import asyncio
import logging
import re
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx

from core import safe_fetch
from services.price_text import country_paying_in

from ..schemas import (
    MatchedProduct,
    ProviderResult,
    SearchProvider,
)
from ..utils import extract_money_from_text
from .base import SEARCH_FAILED, BaseSearchProvider

logger = logging.getLogger(__name__)

# An absolute http(s) URL with a host, and nothing a browser or another parser could read
# another way: no control character, space or backslash anywhere, and no user part (no "@"
# before the path). The rule of services/audit/store_scanner.py's _BROWSER_URL, and stricter
# about backslashes, which a browser reads as "/".
_WEB_URL = re.compile(r"https?://[^\x00-\x20\x7f-\x9f\\/?#@]+(?:[/?#][^\x00-\x20\x7f-\x9f\\]*)?", re.IGNORECASE)

# The markup of DuckDuckGo's "are you a human" page, which it answers a client it throttles
# with: an element of class "anomaly-modal…" or the challenge form. Matched in a tag's own
# class or id attribute, never in a result's text (which the page escapes).
_CHALLENGE_MARKUP = re.compile(
    r"""\b(?:class|id)\s*=\s*["'][^"'<>]*\b(?:anomaly-modal|challenge-form)""", re.IGNORECASE
)


# DuckDuckGo's regions (https://duckduckgo.com/params, 2026-12-31) by country: one for each country that has a currency
# of its own, and Germany's for the euro
_REGIONS = (
    "ar-es au-en br-pt ca-en ch-de cl-es cn-zh co-es cz-cs de-de dk-da hk-tzh hu-hu id-id il-he in-en jp-jp kr-kr mx-es "
    "my-ms no-no nz-en pe-es ph-en pl-pl ro-ro ru-ru se-sv sg-en th-th tr-tr tw-tzh ua-uk us-en vn-vi za-en"
)
_REGION_OF = {region[:2]: region for region in _REGIONS.split()} | {"gb": "uk-en"}
_NO_REGION = "wt-wt"


def _region(currency: str | None) -> str:
    """The region to ask for a merchant with this currency: the United States when it is not known."""
    if not currency:
        return "us-en"
    return _REGION_OF.get((country_paying_in(currency) or "").lower(), _NO_REGION)


class DuckDuckGoProvider(BaseSearchProvider):
    """
    DuckDuckGo search provider.

    Free fallback that scrapes DDG's HTML interface.
    No API key needed, but results are less structured.
    """

    # DDG HTML search endpoint
    ENDPOINT = "https://html.duckduckgo.com/html/"

    # Alternative: DDG lite
    LITE_ENDPOINT = "https://lite.duckduckgo.com/lite/"

    # The hosts of the two endpoints, and the only ones a search request may go to.
    HOSTS = ("html.duckduckgo.com", "lite.duckduckgo.com")

    # After DuckDuckGo refuses a search (403, 429, a challenge page): how long nothing is
    # sent. Five minutes, a judgement: long enough for the address to go quiet (one that
    # keeps searching through a throttle stays throttled longer), short enough for the
    # merchants' searches to resume soon after DuckDuckGo lets go.
    BLOCK_COOLDOWN_SECONDS = 300.0

    # User agent to avoid blocking
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )

    def __init__(
        self,
        timeout: float = 30.0,
        use_lite: bool = False,
        delay_between_requests: float = 1.0,
    ):
        """
        Initialize DuckDuckGo provider.

        Args:
            timeout: Request timeout in seconds
            use_lite: Use lite version (simpler HTML)
            delay_between_requests: Delay to avoid rate limiting
        """
        self.timeout = timeout
        self.use_lite = use_lite
        self.delay = delay_between_requests

        # time.monotonic() when the last request was let through (_respect_rate_limit)
        self._last_request_time: float = float("-inf")
        # time.monotonic() before which nothing is sent: DuckDuckGo refused a search (_block)
        self._blocked_until: float = float("-inf")
        # Held across the wait and the time stamp of _respect_rate_limit; one per event loop
        self._turn_lock: asyncio.Lock | None = None
        self._turn_lock_loop: asyncio.AbstractEventLoop | None = None

    # ─────────────────────────────────────────────────────────────────────────
    # Abstract Property Implementations
    # ─────────────────────────────────────────────────────────────────────────

    @property
    def provider_name(self) -> SearchProvider:
        return SearchProvider.DUCKDUCKGO

    @property
    def requires_api_key(self) -> bool:
        return False  # Free!

    @property
    def rate_limit_per_minute(self) -> int:
        return 30  # Be respectful

    @property
    def cost_per_request(self) -> float:
        return 0.0  # Free

    # ─────────────────────────────────────────────────────────────────────────
    # Abstract Method Implementations
    # ─────────────────────────────────────────────────────────────────────────

    def is_available(self) -> bool:
        """
        No API key is needed: available unless DuckDuckGo refused a search less than
        BLOCK_COOLDOWN_SECONDS ago (is_blocked).
        """
        return not self.is_blocked()

    def is_blocked(self) -> bool:
        """True while nothing may be sent: DuckDuckGo refused a search less than BLOCK_COOLDOWN_SECONDS ago."""
        return time.monotonic() < self._blocked_until

    async def _search(
        self,
        query: str,
        max_results: int,
        currency: str | None = None,
        **kwargs,
    ) -> ProviderResult:
        """
        Search using DuckDuckGo HTML interface.

        Args:
            query: Search query
            max_results: Maximum results to return
            currency: The merchant's; the results of a country that pays in it are asked for

        Returns:
            ProviderResult with products; a failed one, rate_limited, when DuckDuckGo
            refused the search or is still refusing them (nothing is sent then)
        """
        # Rate limiting - be respectful; and nothing at all while DuckDuckGo refuses searches
        if not await self._respect_rate_limit():
            return ProviderResult(
                provider=self.provider_name,
                success=False,
                rate_limited=True,
                error="DuckDuckGo is refusing searches: none is sent until its cooldown ends",
            )

        # Add shopping keywords to improve results
        shopping_query = f"{query} buy price shop"

        endpoint = self.LITE_ENDPOINT if self.use_lite else self.ENDPOINT

        headers = {
            "User-Agent": self.USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
            "Accept-Encoding": "gzip, deflate",
            "Connection": "keep-alive",
            "Upgrade-Insecure-Requests": "1",
        }

        data = {
            "q": shopping_query,
            "b": "",  # No pagination offset
            "kl": _region(currency),
        }

        try:
            # See the module docstring: pinned to a checked public address of DuckDuckGo's
            # own hosts, no redirect followed (a 3xx is raised as an HTTPStatusError below),
            # and no cookie DuckDuckGo sets is kept.
            async with httpx.AsyncClient(
                timeout=self.timeout,
                transport=safe_fetch.PinnedTransport(allowed_hosts=self.HOSTS),
                cookies=safe_fetch.IgnoredCookies(),
                follow_redirects=False,
            ) as client:
                response = await client.post(
                    endpoint,
                    data=data,
                    headers=headers,
                )
                response.raise_for_status()
                html = response.text

            # A throttled client is answered with a challenge page, as a 202 (or a 200): no
            # results page, and no empty one either.
            if response.status_code == 202 or _CHALLENGE_MARKUP.search(html):
                return self._block("Blocked by DuckDuckGo (challenge page)")
            if response.status_code != 200:
                return ProviderResult(
                    provider=self.provider_name,
                    success=False,
                    error=f"HTTP {response.status_code}: no results page",
                )

            # Parse results
            products = self._parse_html_results(html, max_results * 2)

            return ProviderResult(
                provider=self.provider_name,
                success=True,
                products=products[:max_results],
            )

        except httpx.HTTPStatusError as e:
            error_msg = f"HTTP {e.response.status_code}"

            if e.response.status_code == 403:
                return self._block("Blocked by DuckDuckGo (try again later)")
            elif e.response.status_code == 429:
                return self._block("Rate limited by DuckDuckGo (try again later)")
            elif e.response.status_code == 503:
                error_msg = "DuckDuckGo temporarily unavailable"
            elif e.response.is_redirect:
                error_msg = f"HTTP {e.response.status_code}: redirect not followed"

            return ProviderResult(
                provider=self.provider_name,
                success=False,
                error=error_msg,
            )

        except httpx.TimeoutException:
            return ProviderResult(
                provider=self.provider_name,
                success=False,
                error="Request timeout",
            )

        except safe_fetch.SafeFetchError as e:
            # The transport refused: an address that is not public, none at all, a host
            # that is not DuckDuckGo's (nothing was sent), or a redirect whose Location
            # httpx should not read. The message is a fixed text of core.safe_fetch.
            logger.warning("DuckDuckGo request refused: %s", e)
            return ProviderResult(
                provider=self.provider_name,
                success=False,
                error=f"Request refused: {e}",
            )

        except Exception as e:
            # Its type only: `error` reaches the merchant through providers_failed (see SEARCH_FAILED).
            logger.error("DuckDuckGo search failed: %s", type(e).__name__)
            return ProviderResult(
                provider=self.provider_name,
                success=False,
                error=SEARCH_FAILED,
            )

    # ─────────────────────────────────────────────────────────────────────────
    # Private Methods
    # ─────────────────────────────────────────────────────────────────────────

    def _parse_html_results(self, html: str, max_results: int) -> list[MatchedProduct]:
        """
        Parse DuckDuckGo HTML results.

        Args:
            html: Raw HTML response
            max_results: Maximum results to parse

        Returns:
            List of MatchedProduct
        """
        try:
            from bs4 import BeautifulSoup
        except ImportError:
            logger.error("BeautifulSoup not installed. Run: pip install beautifulsoup4")
            return []

        soup = BeautifulSoup(html, "html.parser")
        products = []

        # Find result containers
        # DDG HTML uses .result class
        results = soup.select(".result")

        if not results:
            # Try alternative selectors
            results = soup.select(".links_main")

        if not results:
            # Lite version uses different structure
            results = soup.select("tr")

        for result in results:
            if len(products) >= max_results:
                break

            product = self._parse_result_element(result)
            if product:
                products.append(product)

        return products

    def _parse_result_element(self, element) -> MatchedProduct | None:
        """
        Parse a single result element.

        Args:
            element: BeautifulSoup element

        Returns:
            MatchedProduct or None
        """
        # Try to find link
        link_elem = (
            element.select_one(".result__a") or element.select_one("a.result__url") or element.select_one("a[href]")
        )

        if not link_elem:
            return None

        # Extract URL
        href = link_elem.get("href", "")
        url = self._extract_real_url(href)

        if not url:
            return None

        # Extract title
        title = link_elem.get_text(strip=True)

        # Try to get better title from heading
        title_elem = element.select_one(".result__title")
        if title_elem:
            title = title_elem.get_text(strip=True)

        if not title:
            return None

        # Extract snippet for price
        snippet = ""
        snippet_elem = (
            element.select_one(".result__snippet")
            or element.select_one(".result__body")
            or element.select_one("td:last-child")
        )
        if snippet_elem:
            snippet = snippet_elem.get_text(strip=True)

        # Try to extract price from snippet, also try from title
        money = extract_money_from_text(snippet) or extract_money_from_text(title)

        # Use helper from base class
        return self._create_product(
            title=title,
            url=url,
            price=money.amount if money else None,
            currency=(money and money.currency) or "",
            raw_data={"snippet": snippet},
        )

    def _extract_real_url(self, href: str) -> str | None:
        """
        Extract real URL from DuckDuckGo redirect URL.

        DDG wraps URLs like:
        //duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.amazon.com%2F...

        Args:
            href: Raw href from DDG

        Returns:
            Real URL or None: only an absolute http(s) URL with a host (_is_web_url).
            The uddg parameter can carry any text, a javascript: or data: URL included,
            and these URLs become the links of matched products (2026-12-10).
        """
        if not href:
            return None

        # If it's already a clean URL
        if href.startswith("http://") or href.startswith("https://"):
            return href if self._is_web_url(href) else None

        # Handle DDG redirect format
        if "uddg=" in href:
            try:
                # Parse the redirect URL
                if href.startswith("//"):
                    href = "https:" + href
                elif href.startswith("/"):
                    href = "https://duckduckgo.com" + href

                params = parse_qs(urlsplit(href).query)

                if "uddg" in params:
                    # As parse_qs decoded it, once: the target is percent-encoded once in the
                    # link, and decoding it again turned each %25XX of the real URL into a
                    # raw character ("%2520" a space, "%2522" a quote).
                    real_url = params["uddg"][0]
                    return real_url if self._is_web_url(real_url) else None
            except Exception as e:
                self._log_debug(f"Failed to parse DDG URL: {type(e).__name__}")  # not its text (R10-F)
                return None

        # Handle relative URLs (shouldn't happen but just in case)
        if href.startswith("/"):
            return None  # Skip relative URLs

        return None

    @staticmethod
    def _is_web_url(url: str) -> bool:
        """
        An absolute http(s) URL with a host, as it may be handed on: never a javascript:,
        data: or other scheme, and nothing a browser or another parser could read another
        way (a control character, a space or a backslash anywhere, a user part such as
        "http://amazon.com@evil.example/", a port that is not a number). See _WEB_URL.
        """
        if not isinstance(url, str) or not _WEB_URL.fullmatch(url):
            return False
        try:
            parsed = urlsplit(url)
            host, _port = parsed.hostname, parsed.port  # .port raises ValueError for a port that is not a number
        except ValueError:
            return False
        return bool(host)

    def _turn(self) -> asyncio.Lock:
        """The lock of _respect_rate_limit for the running event loop."""
        # An asyncio.Lock belongs to the loop it first had to wait in, so one made once would
        # fail in the next loop (every test, every TestClient request); as
        # core.safe_fetch.FetchSlots does, one is made per loop (the API has one).
        loop = asyncio.get_running_loop()
        if self._turn_lock is None or self._turn_lock_loop is not loop:
            self._turn_lock_loop, self._turn_lock = loop, asyncio.Lock()
        return self._turn_lock

    async def _respect_rate_limit(self) -> bool:
        """
        Wait for this request's turn: at least `delay` seconds after the request before it,
        requests made at the same moment included (they queue on one lock held across the
        wait and the time stamp, in time.monotonic()).

        Returns False, and nothing may be sent, while DuckDuckGo is refusing searches
        (is_blocked), checked again after the wait: a request that was waiting when a
        refusal came in is not sent either.
        """
        async with self._turn():
            if self.is_blocked():
                return False
            wait_time = self._last_request_time + self.delay - time.monotonic()
            if wait_time > 0:
                self._log_debug(f"Rate limiting: waiting {wait_time:.2f}s")
                await asyncio.sleep(wait_time)
                if self.is_blocked():
                    return False
            self._last_request_time = time.monotonic()
            return True

    def _block(self, error: str) -> ProviderResult:
        """DuckDuckGo refused a search: a failed one, and nothing is sent for BLOCK_COOLDOWN_SECONDS."""
        self._blocked_until = time.monotonic() + self.BLOCK_COOLDOWN_SECONDS
        logger.warning(
            "DuckDuckGo refused a search (%s): no search is sent for %.0f s", error, self.BLOCK_COOLDOWN_SECONDS
        )
        return ProviderResult(
            provider=self.provider_name,
            success=False,
            rate_limited=True,
            error=error,
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Public Utility Methods
    # ─────────────────────────────────────────────────────────────────────────

    def get_usage_stats(self) -> dict[str, Any]:
        """Get usage statistics."""
        return {
            "provider": self.provider_name.value,
            "requires_api_key": False,
            "cost": "Free",
            "note": "No usage limits tracked (be respectful)",
        }
