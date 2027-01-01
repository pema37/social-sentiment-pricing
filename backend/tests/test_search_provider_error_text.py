"""The search providers answer a fixed text for an unexpected failure and log its type only (2026-12-21).

ProviderResult.error reaches the merchant: CompetitorMatchingService puts it into providers_failed,
which POST /competitors/matching returns, and the matching hook shows it ("Errors: serpapi: ...").
An exception's text is no message for the merchant, and the rule for logs (BUG-475) is the
error's type: the providers logged it with logger.exception, whose traceback carries the text.
SerpAPI's check_api_status returned str(httpx.HTTPStatusError), and that text is the request URL,
whose query carries the api_key.
"""

import importlib
import sys
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

# The services package reaches db.session, which builds its engines at import: stubbed first, as the
# other competitor-matching tests do, so the imports below come after it.
for mod in ["db.session"]:
    if mod not in sys.modules:
        sys.modules[mod] = MagicMock()

from services.competitor_matching.providers.base import SEARCH_FAILED, BaseSearchProvider
from services.competitor_matching.providers.duckduckgo import DuckDuckGoProvider
from services.competitor_matching.providers.google_custom import GoogleCustomSearchProvider
from services.competitor_matching.providers.serpapi import SerpAPIProvider
from services.competitor_matching.schemas import MatchSearchRequest, MatchStatus, SearchProvider
from services.competitor_matching.service import CompetitorMatchingService

SECRET = "SECRET-IN-THE-ERROR"
KEY = "test-serpapi-key-0123456789"


def _client(method, error):
    """A stand-in for httpx.AsyncClient whose `method` raises `error`."""
    instance = AsyncMock()
    setattr(instance, method, AsyncMock(side_effect=error))
    instance.__aenter__ = AsyncMock(return_value=instance)
    instance.__aexit__ = AsyncMock(return_value=False)
    return MagicMock(return_value=instance)


def _duckduckgo():
    provider = DuckDuckGoProvider(delay_between_requests=0)
    provider._last_request_time = 0
    return provider


PROVIDERS = [
    pytest.param("serpapi", lambda: SerpAPIProvider(api_key=KEY), "get", id="serpapi"),
    pytest.param(
        "google_custom",
        lambda: GoogleCustomSearchProvider(api_key=KEY, search_engine_id="cx"),
        "get",
        id="google_custom",
    ),
    pytest.param("duckduckgo", _duckduckgo, "post", id="duckduckgo"),
]


def _module(name):
    return importlib.import_module(f"services.competitor_matching.providers.{name}")


@pytest.fixture
def log(monkeypatch):
    """Each provider module's logger, replaced by one recorder."""
    recorder = MagicMock(name="logger")
    for name in ("base", "serpapi", "google_custom", "duckduckgo"):
        monkeypatch.setattr(_module(name), "logger", recorder)
    return recorder


def _logged_text(recorder):
    return str(recorder.mock_calls)


class TestAnUnexpectedFailure:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("name,build,method", PROVIDERS)
    async def test_answers_the_fixed_text_and_logs_the_type(self, monkeypatch, log, name, build, method):
        monkeypatch.setattr(_module(name).httpx, "AsyncClient", _client(method, RuntimeError(f"reset {SECRET}")))

        result = await build()._search("Widget", max_results=5)

        assert (result.success, result.error) == (False, SEARCH_FAILED)
        log.error.assert_called_once()
        assert "RuntimeError" in _logged_text(log)
        assert SECRET not in _logged_text(log)
        log.exception.assert_not_called()  # its traceback would carry the text

    @pytest.mark.asyncio
    async def test_the_base_class_answers_the_fixed_text_and_logs_the_type(self, log):
        class Exploding(BaseSearchProvider):
            @property
            def provider_name(self) -> SearchProvider:
                return SearchProvider.SERPAPI_GOOGLE_SHOPPING

            @property
            def requires_api_key(self) -> bool:
                return False

            def is_available(self) -> bool:
                return True

            async def _search(self, query, max_results, **kwargs):
                raise RuntimeError(f"exploded {SECRET}")

        result = await Exploding().search(MatchSearchRequest(product_name="Widget Pro"))

        assert (result.success, result.error) == (False, SEARCH_FAILED)
        assert result.response_time_ms >= 0
        assert "RuntimeError" in _logged_text(log)
        assert SECRET not in _logged_text(log)
        log.exception.assert_not_called()

    def test_the_fixed_text(self):
        assert SEARCH_FAILED == "Search failed"


class TestAnAnswerThatHoldsAnError:
    """Status 200 with an "error" inside: its text is the provider's, not one for the merchant (2026-12-30)."""

    @staticmethod
    async def _search(monkeypatch, provider, answer):
        """What the matching service makes of a provider that answers this."""
        client = httpx.AsyncClient
        wire = httpx.MockTransport(lambda _request: httpx.Response(200, json=answer))
        monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client(transport=wire))
        request = MatchSearchRequest(product_name="Widget Pro")
        result = await provider.search(request)
        return CompetitorMatchingService.__new__(CompetitorMatchingService)._aggregate_results([result], request)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("build", "error"),
        [
            pytest.param(PROVIDERS[0].values[1], f"Your plan ends: {SECRET}", id="serpapi"),
            pytest.param(PROVIDERS[1].values[1], {"code": 400, "message": SECRET}, id="google_custom"),
            pytest.param(PROVIDERS[1].values[1], SECRET, id="google_custom, a bare text"),
        ],
    )
    async def test_the_merchant_reads_the_fixed_text_and_the_log_says_what_failed(self, monkeypatch, log, build, error):
        provider = build()

        answer = await self._search(monkeypatch, provider, {"error": error})

        assert answer.status == MatchStatus.FAILED
        assert answer.providers_failed == [f"{provider.provider_name.value}: {SEARCH_FAILED}"]
        log.warning.assert_called_once_with(
            f"[{provider.provider_name.value}] Search failed: the answer holds an error"
        )
        assert SECRET not in _logged_text(log)

    @pytest.mark.asyncio
    async def test_a_search_that_found_nothing_is_no_failure(self, monkeypatch, log):
        nothing = {"error": "Google hasn't returned any results for this query."}

        answer = await self._search(monkeypatch, SerpAPIProvider(api_key=KEY), nothing)

        assert (answer.status, answer.products, answer.providers_failed) == (MatchStatus.SUCCESS, [], [])
        assert answer.providers_used == [SearchProvider.SERPAPI_GOOGLE_SHOPPING]
        log.warning.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_spent_quota_is_still_named(self, monkeypatch, log):
        spent = {"error": {"code": 429, "message": SECRET}}

        answer = await self._search(monkeypatch, PROVIDERS[1].values[1](), spent)

        assert answer.providers_failed == ["google_custom_search: Daily quota exceeded (100 free searches)"]


class TestSerpApiAccountCheck:
    @pytest.mark.asyncio
    async def test_a_refused_key_is_reported_by_its_status_without_the_url(self, monkeypatch):
        request = httpx.Request("GET", "https://serpapi.com/account.json", params={"api_key": KEY})
        response = httpx.Response(401, request=request)
        error = httpx.HTTPStatusError(
            f"Client error '401 Unauthorized' for url '{request.url}'", request=request, response=response
        )
        assert KEY in str(error)  # what the route returned
        monkeypatch.setattr(_module("serpapi").httpx, "AsyncClient", _client("get", error))

        status = await SerpAPIProvider(api_key=KEY).check_api_status()

        assert status == {"status": "error", "error": "HTTP 401"}
        assert KEY not in repr(status)

    @pytest.mark.asyncio
    async def test_another_failure_is_reported_by_its_type(self, monkeypatch):
        monkeypatch.setattr(
            _module("serpapi").httpx, "AsyncClient", _client("get", httpx.ConnectError(f"refused {SECRET}"))
        )

        status = await SerpAPIProvider(api_key=KEY).check_api_status()

        assert status == {"status": "error", "error": "ConnectError"}
