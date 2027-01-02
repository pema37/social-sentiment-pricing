"""
The search for competitors looks in a country that pays in the merchant's currency (BUG-685).

It looked in the United States, whatever the merchant's store sells in. Prices in another currency are left out of the
comparisons (BUG-625), so what it found for a merchant in Britain counted for nothing.
"""
# ruff: noqa: F811

from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest

from services.competitor_matching import service as matching
from services.competitor_matching.providers.duckduckgo import DuckDuckGoProvider
from services.competitor_matching.providers.serpapi import SerpAPIProvider
from services.competitor_matching.schemas import MatchedProduct, MatchSearchRequest, ProviderResult, SearchProvider
from services.market_intelligence import IntelligenceRequest, ScoutAgent
from services.price_text import country_paying_in, currency_where_paid
from services.youcom_client import SearchResponse, YouComClient
from tests.test_duckduckgo_provider_pinning import network  # noqa: F401  a fixture

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("currency", "country"),
    [("GBP", "GB"), ("CHF", "CH"), ("USD", "US"), ("EUR", "DE"), ("XOF", None), ("", None), (None, None)],
)
async def test_a_country_that_pays_in_a_currency(currency, country):
    assert country_paying_in(currency) == country


@pytest.mark.parametrize(
    ("label", "paid_in", "currency"),
    [
        ("$49.99", "CAD", "CAD"),
        ("$49.99", "EUR", None),
        ("$49.99", None, None),
        ("US$49.99", "CAD", "USD"),
        ("€49.99", "GBP", "EUR"),
        ("49.99", "GBP", "GBP"),
        ("", "GBP", "GBP"),
        ("¥2,980", "JPY", "JPY"),
        ("¥2,980", "USD", None),
        ("1 299 kr", "SEK", None),  # Norway and Denmark write it too, and it is no sign
    ],
)
async def test_the_currency_of_a_label_where_that_currency_is_paid(label, paid_in, currency):
    assert currency_where_paid(label, paid_in) == currency


@pytest.mark.parametrize(
    ("currency", "country", "of_a_bare_dollar"),
    [
        (None, "us", "USD"),
        ("USD", "us", "USD"),
        ("CAD", "ca", "CAD"),
        ("GBP", "gb", ""),
        ("EUR", "de", ""),
        ("KES", "us", "USD"),  # no Google Shopping in Kenya: as for a merchant whose currency is not known
        ("XOF", "us", "USD"),
    ],
)
async def test_google_shopping_is_asked_for_that_country(monkeypatch, currency, country, of_a_bare_dollar):
    asked, client = [], httpx.AsyncClient
    item = {"title": "Widget Pro", "link": "https://shop.example/widget", "price": "$49.99", "source": "Shop"}

    def answer(request):
        asked.append(request.url.params["gl"])
        return httpx.Response(200, json={"shopping_results": [item], "inline_shopping_results": [item]})

    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client(transport=httpx.MockTransport(answer)))

    found = await SerpAPIProvider(api_key="key").search(MatchSearchRequest("Widget Pro", currency=currency))

    assert asked == [country]
    assert [product.currency for product in found.products] == [of_a_bare_dollar] * 2


@pytest.mark.parametrize(
    ("currency", "region"),
    [(None, "us-en"), ("USD", "us-en"), ("GBP", "uk-en"), ("CAD", "ca-en"), ("EUR", "de-de"), ("AED", "wt-wt")],
)
async def test_duckduckgo_is_asked_for_that_region(network, currency, region):
    await DuckDuckGoProvider(delay_between_requests=0).search(MatchSearchRequest("Widget Pro", currency=currency))

    [request] = network.requests
    assert parse_qs(request.content.decode("ascii"))["kl"] == [region]


@pytest.mark.parametrize(
    ("currency", "country"), [(None, "US"), ("USD", "US"), ("GBP", "GB"), ("EUR", "DE"), ("AED", "US")]
)
async def test_youcom_is_asked_for_that_country(currency, country):
    client = YouComClient(api_key="key")
    client.search = AsyncMock(return_value=SearchResponse(query="q"))

    await client.search_competitor_prices("Widget Pro", currency=currency)

    assert client.search.await_args.kwargs["country"] == country


async def test_the_market_page_searches_in_the_currency_it_was_given():
    searches = {name: AsyncMock(return_value=SearchResponse(query="q")) for name in ("prices", "sentiment")}
    client = SimpleNamespace(search_competitor_prices=searches["prices"], search_market_sentiment=searches["sentiment"])

    request = IntelligenceRequest(product_name="Widget Pro", current_price=20.0, currency="GBP")
    assert [event async for event in ScoutAgent(client).gather(request)]

    assert searches["prices"].await_args.kwargs["currency"] == "GBP"


async def test_an_answer_for_one_currency_is_not_kept_for_another(monkeypatch):
    asked = []

    class Provider:
        provider_name = SearchProvider.DUCKDUCKGO

        async def search(self, request):
            asked.append(request.currency)
            shop = MatchedProduct(title="Widget Pro", url=f"https://shop.example/{request.currency}")
            return ProviderResult(provider=self.provider_name, success=True, products=[shop])

    service = matching.CompetitorMatchingService()
    monkeypatch.setattr(service, "_select_providers", lambda requested: [Provider()])

    found = [
        (await service.find_competitors("Widget Pro", our_currency=currency)).products[0].url.rpartition("/")[2]
        for currency in ("GBP", "CAD", None, "GBP")
    ]

    assert found == ["GBP", "CAD", "None", "GBP"]
    assert asked == ["GBP", "CAD", None]  # the last one is the first one's, from the cache
