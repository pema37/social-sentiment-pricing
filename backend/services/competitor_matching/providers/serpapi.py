# backend/services/competitor_matching/providers/serpapi.py

"""
SerpAPI Provider - Google Shopping Search

SerpAPI provides access to Google Shopping results with:
- Product prices, images, ratings
- Merchant information
- High accuracy and reliability

Pricing: ~$50/month for 5,000 searches
Docs: https://serpapi.com/google-shopping-api
"""

import contextlib
import logging
from typing import Any

import httpx

from core.config import settings
from services.price_text import country_paying_in, currency_where_paid

from ..schemas import (
    MatchedProduct,
    ProviderResult,
    SearchProvider,
)
from .base import SEARCH_FAILED, BaseSearchProvider

logger = logging.getLogger(__name__)

# Where SerpAPI has Google Shopping (https://serpapi.com/google-shopping-countries, 2026-12-31)
_COUNTRIES = (
    "ae ai ar at au aw be bm br ca cc ch cl co cx cz de dk es fi fk fr gb gf gl gp gr gs hk hm hu id ie il in io it jp "
    "kr ky mq ms mx my nc nf nl no nz pf ph pl pm pt re ro ru sa se sg sk tc tf th tk tr tw ua us vg vn wf yt za"
)


class SerpAPIProvider(BaseSearchProvider):
    """
    Google Shopping search via SerpAPI.

    This is the highest quality provider, returning structured
    product data including prices, ratings, and images.
    """

    ENDPOINT = "https://serpapi.com/search.json"

    def __init__(
        self,
        api_key: str | None = None,
        timeout: float = 30.0,
        country: str = "us",
        language: str = "en",
    ):
        """
        Initialize SerpAPI provider.

        Args:
            api_key: SerpAPI key (or set SERPAPI_KEY env var)
            timeout: Request timeout in seconds
            country: Country code for results (us, uk, ca, etc.) when the merchant's currency
                is not known or names no country with Google Shopping
            language: Language code (en, fr, de, etc.)
        """
        self._explicit_api_key = api_key
        self.timeout = timeout
        self.country = country
        self.language = language

        # Track usage
        self._requests_made = 0

    @property
    def api_key(self) -> str | None:
        return self._explicit_api_key or settings.SERPAPI_KEY

    # ─────────────────────────────────────────────────────────────────────────
    # Abstract Property Implementations
    # ─────────────────────────────────────────────────────────────────────────

    @property
    def provider_name(self) -> SearchProvider:
        return SearchProvider.SERPAPI_GOOGLE_SHOPPING

    @property
    def requires_api_key(self) -> bool:
        return True

    @property
    def rate_limit_per_minute(self) -> int:
        return 100  # SerpAPI is generous

    @property
    def cost_per_request(self) -> float:
        return 0.01  # ~$50 for 5000 searches

    # ─────────────────────────────────────────────────────────────────────────
    # Abstract Method Implementations
    # ─────────────────────────────────────────────────────────────────────────

    def is_available(self) -> bool:
        """Check if SerpAPI is configured."""
        return bool(self.api_key)

    async def _search(
        self,
        query: str,
        max_results: int,
        currency: str | None = None,
        **kwargs,
    ) -> ProviderResult:
        """
        Search Google Shopping via SerpAPI.

        Args:
            query: Search query
            max_results: Maximum results to return
            currency: The merchant's; the search is made in a country that pays in it

        Returns:
            ProviderResult with products
        """
        country = (country_paying_in(currency) or "").lower()
        if country not in _COUNTRIES.split():
            country, currency = self.country, None
        params = {
            "engine": "google_shopping",
            "q": query,
            "api_key": self.api_key,
            "num": min(max_results * 2, 40),  # Get extra for filtering
            "hl": self.language,
            "gl": country,
        }

        # Optional: filter by price range
        if kwargs.get("min_price"):
            params["tbs"] = f"price:1,ppr_min:{kwargs['min_price']}"
        if kwargs.get("max_price"):
            price_filter = params.get("tbs", "")
            params["tbs"] = f"{price_filter},ppr_max:{kwargs['max_price']}"

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(self.ENDPOINT, params=params)
                response.raise_for_status()
                data = response.json()

            self._requests_made += 1

            # A search without results holds an error too ("Google hasn't returned any results ..."):
            # it is a search that found nothing, no failure.
            if "error" in data and "returned any results" not in str(data["error"]):
                return ProviderResult(
                    provider=self.provider_name,
                    success=False,
                    error=SEARCH_FAILED,
                    logged_as="the answer holds an error",
                )

            # Parse shopping results
            products = self._parse_results(data, currency)

            return ProviderResult(
                provider=self.provider_name,
                success=True,
                products=products[:max_results],
                credits_used=1,
            )

        except httpx.HTTPStatusError as e:
            error_msg = f"HTTP {e.response.status_code}"

            # Check for specific errors
            if e.response.status_code == 401:
                error_msg = "Invalid API key"
            elif e.response.status_code == 429:
                error_msg = "Rate limit exceeded"
                return ProviderResult(
                    provider=self.provider_name,
                    success=False,
                    error=error_msg,
                    rate_limited=True,
                )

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

        except Exception as e:
            # Its type only: `error` reaches the merchant through providers_failed (see SEARCH_FAILED).
            logger.error("SerpAPI search failed: %s", type(e).__name__)
            return ProviderResult(
                provider=self.provider_name,
                success=False,
                error=SEARCH_FAILED,
            )

    # ─────────────────────────────────────────────────────────────────────────
    # Private Methods
    # ─────────────────────────────────────────────────────────────────────────

    def _parse_results(self, data: dict[str, Any], paid_in: str | None = None) -> list[MatchedProduct]:
        """
        Parse SerpAPI shopping results into MatchedProduct objects.

        Args:
            data: Raw API response
            paid_in: The merchant's currency, when a country that pays in it was searched

        Returns:
            List of MatchedProduct
        """
        products = []

        shopping_results = data.get("shopping_results", [])

        for item in shopping_results:
            product = self._parse_item(item, paid_in)
            if product:
                products.append(product)

        # Also check inline shopping results
        inline_results = data.get("inline_shopping_results", [])
        for item in inline_results:
            product = self._parse_item(item, paid_in)
            if product:
                products.append(product)

        return products

    def _parse_item(self, item: dict[str, Any], paid_in: str | None = None) -> MatchedProduct | None:
        """
        Parse a single shopping result item.

        Args:
            item: Single result from API
            paid_in: The merchant's currency, when a country that pays in it was searched

        Returns:
            MatchedProduct or None
        """
        title = item.get("title", "")
        url = item.get("link", "")

        if not title or not url:
            return None

        # Extract price - SerpAPI provides multiple formats
        price = None
        if "extracted_price" in item:
            price = item["extracted_price"]
        elif "price" in item:
            # Price string like "$29.99"
            price = item["price"]

        # Extract rating
        rating = None
        if "rating" in item:
            with contextlib.suppress(ValueError, TypeError):
                rating = float(item["rating"])

        # Extract reviews count
        reviews = None
        if "reviews" in item:
            with contextlib.suppress(ValueError, TypeError):
                reviews = int(item["reviews"])

        # Check stock status
        in_stock = True
        if item.get("availability"):
            availability = item["availability"].lower()
            in_stock = "out of stock" not in availability

        # Use helper from base class
        return self._create_product(
            title=title,
            url=url,
            price=price,
            merchant=item.get("source", ""),
            image_url=item.get("thumbnail"),
            rating=rating,
            reviews_count=reviews,
            currency=self._extract_currency(item, paid_in),
            in_stock=in_stock,
            raw_data=item,
        )

    def _extract_currency(self, item: dict[str, Any], paid_in: str | None = None) -> str:
        """
        The currency of the item's price: the one its text names, else that of the country that was
        searched (`paid_in`; without it US dollars in a search of the United States), for a bare
        number or a sign it writes too, else "" (not known).
        """
        paid_in = paid_in or ("USD" if self.country == "us" else None)
        return currency_where_paid(str(item.get("price") or ""), paid_in) or ""

    # ─────────────────────────────────────────────────────────────────────────
    # Public Utility Methods
    # ─────────────────────────────────────────────────────────────────────────

    def get_usage_stats(self) -> dict[str, Any]:
        """Get usage statistics."""
        return {
            "provider": self.provider_name.value,
            "requests_made": self._requests_made,
            "estimated_cost": self._requests_made * self.cost_per_request,
        }

    async def check_api_status(self) -> dict[str, Any]:
        """
        Check API key status and remaining credits.

        Returns:
            Dict with status info
        """
        if not self.api_key:
            return {"status": "not_configured"}

        try:
            params = {
                "api_key": self.api_key,
            }

            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(
                    "https://serpapi.com/account.json",
                    params=params,
                )
                response.raise_for_status()
                data = response.json()

            return {
                "status": "active",
                "plan": data.get("plan_name"),
                "searches_remaining": data.get("total_searches_left"),
                "this_month": data.get("this_month_usage"),
            }

        except httpx.HTTPStatusError as e:
            # Never str(e): its text is the request URL, and the URL carries the api_key.
            return {"status": "error", "error": f"HTTP {e.response.status_code}"}
        except Exception as e:
            return {"status": "error", "error": type(e).__name__}
