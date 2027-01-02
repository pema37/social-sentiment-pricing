"""
POST /api/v1/competitors/match/search, through the real route
(api/v1/routes/competitors/matching.py), the real matching service and its real provider
registry.

After DuckDuckGo refuses a search (a 403, a 429 or its challenge page) the provider sends
nothing for its cooldown and is not available meanwhile. On a deployment without a paid
provider (no SerpAPI key, no Google Custom Search engine) a merchant's search then has no
provider at all: it failed with providers_failed empty, and the merchants' page
(frontend/lib/hooks/use-competitor-matching.ts) said "No results found", as if the product
had no competitors. The answer now names the provider that is refusing searches, and the
page shows it ("Errors: ...").

Each search a provider is asked for counts against the user's budget (BUG-715, 2026-12-24).

The route module is loaded from its file on freshly imported application modules and the
real settings (tests/test_competitor_scrape_route.py does the same): run with test values in
the environment and without backend/.env, as CI does. Replaced: who is signed in, and the
network beneath core.safe_fetch (a stand-in that fails the test on any request).
"""

import contextlib
import importlib
import importlib.util
import socket
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI

# The first test pays for importing the models, the database layer and the services.
pytestmark = pytest.mark.timeout(180)

ROUTE_FILE = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "competitors" / "matching.py"
REFUSING = "duckduckgo: refusing searches for a few minutes (rate limited)"


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: the route is loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: the route is loaded on the real core.logging."""


# Everything first-party except models.*: a SQLModel table can be defined only once per
# process, so the table modules that are already imported are reused.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module")
def route():
    """matching.py on freshly imported application modules (other test files' copies may hold their stand-ins)."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            spec = importlib.util.spec_from_file_location("competitor_matching_route_tests_matching", ROUTE_FILE)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        yield SimpleNamespace(
            matching=module,
            providers=importlib.import_module("services.competitor_matching.providers"),
            schemas=importlib.import_module("services.competitor_matching.schemas"),
        )
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


@pytest.fixture
def no_network(route):
    """The wire under core.safe_fetch: any request fails the test (none should be sent)."""
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise AssertionError("no request should be sent")

    with patch("core.safe_fetch._wire_transport", side_effect=lambda verify: httpx.MockTransport(handle)):
        yield requests
    assert requests == []


@pytest.fixture
def deployment_without_paid_providers(route, monkeypatch):
    """The process's registry as a deployment without SerpAPI or Google Custom Search keys has it."""
    registry = route.providers.provider_registry
    search_provider = route.schemas.SearchProvider
    for name in (search_provider.SERPAPI_GOOGLE_SHOPPING, search_provider.GOOGLE_CUSTOM_SEARCH):
        provider = registry.get(name)
        if provider is not None:
            monkeypatch.setattr(provider, "is_available", lambda: False)
    duckduckgo = registry.get(search_provider.DUCKDUCKGO)
    monkeypatch.setattr(duckduckgo, "_blocked_until", float("-inf"))
    monkeypatch.setattr(duckduckgo, "delay", 0)
    route.matching.competitor_matching_service.clear_cache()
    yield duckduckgo
    route.matching.competitor_matching_service.clear_cache()


async def post(route, path: str, body: dict, user_id: uuid.UUID | None = None, db=None) -> httpx.Response:
    app = FastAPI()
    app.include_router(route.matching.router, prefix="/api/v1/competitors")
    app.dependency_overrides[route.matching.get_current_user] = lambda: SimpleNamespace(id=user_id or uuid.uuid4())
    if db is not None:
        app.dependency_overrides[route.matching.get_db] = lambda: db
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://api.actualprice.test"
    ) as client:
        return await client.post(path, json=body)


@pytest.mark.asyncio
async def test_a_search_while_duckduckgo_cools_down_says_why_it_found_nothing(
    route, no_network, deployment_without_paid_providers, monkeypatch
):
    duckduckgo = deployment_without_paid_providers
    monkeypatch.setattr(duckduckgo, "_blocked_until", time.monotonic() + duckduckgo.BLOCK_COOLDOWN_SECONDS)

    response = await post(route, "/api/v1/competitors/match/search", {"product_name": "Blue Widget"})

    assert response.status_code == 200
    body = response.json()
    assert (body["success"], body["status"], body["products"], body["total_found"]) == (False, "failed", [], 0)
    assert body["providers_failed"] == [REFUSING]  # what the merchants' page shows ("Errors: ...")
    assert body["providers_used"] == []


@pytest.mark.asyncio
async def test_a_refusal_during_the_search_is_named_too(route, deployment_without_paid_providers):
    """DuckDuckGo refuses the search itself (a 403): the provider's own words, as before."""
    requests: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(403, text="Forbidden")

    def getaddrinfo(host, *args, **kwargs):
        assert host == "html.duckduckgo.com"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    with (
        patch("core.safe_fetch._wire_transport", side_effect=lambda verify: httpx.MockTransport(refuse)),
        patch("core.url_validation.socket.getaddrinfo", side_effect=getaddrinfo),
    ):
        refused = await post(route, "/api/v1/competitors/match/search", {"product_name": "Blue Widget"})
        during_cooldown = await post(route, "/api/v1/competitors/match/search", {"product_name": "Red Widget"})

    assert refused.json()["providers_failed"] == ["duckduckgo: Blocked by DuckDuckGo (try again later)"]
    assert during_cooldown.json()["providers_failed"] == [REFUSING]
    assert len(requests) == 1  # nothing was sent during the cooldown
    assert deployment_without_paid_providers.is_blocked()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "status", "failed"),
    [
        ("WORDS OF THE PROVIDER", "failed", ["serpapi_google_shopping: Search failed"]),
        ("Google hasn't returned any results for this query.", "success", []),
    ],
)
async def test_an_error_inside_the_providers_answer_is_not_passed_on(
    route, no_network, deployment_without_paid_providers, monkeypatch, error, status, failed
):
    """SerpAPI answers 200 with an "error": its words reached the page, also when it only found nothing (2026-12-30)."""
    duckduckgo = deployment_without_paid_providers
    monkeypatch.setattr(duckduckgo, "_blocked_until", time.monotonic() + duckduckgo.BLOCK_COOLDOWN_SECONDS)
    serpapi = route.providers.provider_registry.get(route.schemas.SearchProvider.SERPAPI_GOOGLE_SHOPPING)
    monkeypatch.setattr(serpapi, "is_available", lambda: True)
    client = httpx.AsyncClient
    wire = httpx.MockTransport(lambda _request: httpx.Response(200, json={"error": error}))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client(**{"transport": wire, **options}))

    response = await post(route, "/api/v1/competitors/match/search", {"product_name": "Blue Widget"})

    body = response.json()
    assert (response.status_code, body["status"], body["products"]) == (200, status, [])
    assert body["providers_failed"] == failed
    assert "WORDS OF THE PROVIDER" not in response.text


# ───────────────────── The search budget (BUG-715) ──────────────────

SEARCH = "/api/v1/competitors/match/search"
PRODUCT = "/api/v1/competitors/match/product"
BULK = "/api/v1/competitors/match/bulk"
NOT_SEARCHED = "Not searched: too many searches for now. Please try again later."


class Catalog:
    """The session of a merchant with these products: db.get, the bulk route's one SELECT, and the end of the read."""

    def __init__(self, user_id, *names):
        self.products = {
            product_id: SimpleNamespace(
                id=product_id,
                user_id=user_id,
                name=name,
                keywords=None,
                category=None,
                current_price=None,
                base_price=None,
            )
            for product_id, name in ((uuid.uuid4(), name) for name in names)
        }

    async def get(self, _model, product_id):
        return self.products.get(product_id)

    async def execute(self, _statement):
        products = SimpleNamespace(all=lambda: list(self.products.values()))
        return SimpleNamespace(scalars=lambda: products, tuples=list)  # no store that says its currency

    async def commit(self):
        pass


@pytest.fixture
def searches(route, deployment_without_paid_providers, monkeypatch):
    """The names the providers are asked for. Each search finds one offer; a user has two a minute."""
    asked: list[str] = []

    async def search(request, providers):
        asked.append(request.product_name)
        offer = route.schemas.MatchedProduct(
            title=request.product_name, url="https://mart.example/item", merchant_domain="mart.example"
        )
        return [route.schemas.ProviderResult(provider=providers[0].provider_name, success=True, products=[offer])]

    async def no_currency(_db, _user_id, _product_id):
        return None

    monkeypatch.setattr(route.matching.competitor_matching_service, "_search_all_providers", search)
    monkeypatch.setattr(route.matching, "_own_currency", no_currency)
    rate_limit = importlib.import_module("core.rate_limit")
    assert rate_limit.charge_competitor_search is route.matching.charge_competitor_search
    monkeypatch.setattr(rate_limit, "COMPETITOR_SEARCH_RATE_LIMIT", "2/minute;50/day")
    return asked


@pytest.mark.asyncio
async def test_a_search_over_the_budget_is_refused_before_a_provider_is_asked(route, searches):
    user, other = uuid.uuid4(), uuid.uuid4()

    answers = [await post(route, SEARCH, {"product_name": name}, user) for name in ("Mug one", "Mug two", "Mug three")]
    of_another = await post(route, SEARCH, {"product_name": "Mug four"}, other)

    assert [answer.status_code for answer in answers] == [200, 200, 429]
    assert answers[2].json() == {"detail": "Too many requests. Please try again later."}
    assert 1 <= int(answers[2].headers["Retry-After"]) <= 60
    assert of_another.status_code == 200
    assert searches == ["Mug one", "Mug two", "Mug four"]


@pytest.mark.asyncio
async def test_an_answer_from_the_cache_costs_nothing(route, searches):
    user = uuid.uuid4()
    bodies = [{"product_name": "Mug one"}] * 4 + [{"product_name": "Mug one", "use_cache": False}] * 2

    answers = [await post(route, SEARCH, body, user) for body in bodies]

    assert [answer.status_code for answer in answers] == [200] * 5 + [429]
    assert [answer.json().get("cached") for answer in answers] == [False, True, True, True, False, None]
    assert searches == ["Mug one", "Mug one"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "field"),
    [
        (SEARCH, "keywords"),
        (SEARCH, "exclude_domains"),
        (SEARCH, "preferred_merchants"),
        (PRODUCT, "exclude_domains"),
        (PRODUCT, "preferred_merchants"),
    ],
)
async def test_a_search_takes_a_thousand_words_of_a_kind(route, searches, path, field):
    """
    Each offer it finds is compared with every one of them: 100,000 domains took ten seconds (BUG-673). A product can
    have a thousand keywords, and the page searches with all of them.
    """
    user = uuid.uuid4()
    catalog = Catalog(user, "Mug one")
    body = {"product_name": "Mug one", "product_id": str(next(iter(catalog.products)))}

    answers = [
        await post(route, path, {**body, field: words}, user, catalog)
        for words in (["mug.example"] * 1_000, ["mug.example"] * 1_001, ["x" * 256])
    ]

    assert [answer.status_code for answer in answers] == [200, 422, 422]
    assert searches == ["Mug one"]


@pytest.mark.asyncio
async def test_a_product_match_counts_too(route, searches):
    user = uuid.uuid4()
    catalog = Catalog(user, "Mug one", "Mug two", "Mug three")

    answers = [await post(route, PRODUCT, {"product_id": str(key)}, user, catalog) for key in catalog.products]

    assert [answer.status_code for answer in answers] == [200, 200, 429]
    assert searches == ["Mug one", "Mug two"]


@pytest.mark.asyncio
async def test_a_bulk_match_answers_what_the_budget_covers_and_names_the_rest(route, searches):
    user = uuid.uuid4()
    catalog = Catalog(user, "Mug one", "Mug two", "Mug three", "Mug four")
    body = {"product_ids": [str(key) for key in catalog.products]}

    first = await post(route, BULK, body, user, catalog)
    again = await post(route, BULK, body, user, catalog)  # the first two from the cache

    for answer in (first, again):
        results = list(answer.json()["results"].values())
        assert (answer.status_code, answer.json()["total_products"]) == (200, 4)
        assert [result["success"] for result in results] == [True, True, False, False]
        assert [result.get("error") for result in results] == [None, None, NOT_SEARCHED, NOT_SEARCHED]
    assert searches == ["Mug one", "Mug two"]


@pytest.mark.asyncio
async def test_a_bulk_match_with_nothing_left_is_a_429(route, searches):
    user = uuid.uuid4()
    for name in ("Mug one", "Mug two"):
        await post(route, SEARCH, {"product_name": name}, user)
    catalog = Catalog(user, "Mug three", "Mug four")

    answer = await post(route, BULK, {"product_ids": [str(key) for key in catalog.products]}, user, catalog)

    assert answer.status_code == 429
    assert int(answer.headers["Retry-After"]) >= 1
    assert searches == ["Mug one", "Mug two"]
