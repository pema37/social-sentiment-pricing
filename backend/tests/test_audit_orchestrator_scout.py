"""
The Scout step of the Price Check pipeline finds competitor prices
(services/audit/audit_orchestrator.py; BUG-322).

It awaited CompetitorMatchingService.search(), which does not exist: the AttributeError
was swallowed by the step's own except clause, and every scan ran without a single
competitor price point. It now calls find_competitors() and turns the products found with
a usable price into the CompetitorMatch price points the Strategist and the report read.
It searches DuckDuckGo alone: anyone can start a scan, and SerpAPI and Google Custom Search
bill by the query.

Since it searches (2026-12-10): the scans of the whole process search at most two at a
time and within a budget (a token bucket and a daily cap), and stop, saying so, when the
budget or DuckDuckGo refuses; a search asks for ten results and keeps at most three price
points, each within a third to three times the product's own price, named after the
result's host; the store's own domain is excluded without a trailing dot; and the scans
have a matching service, and so a cache, of their own.

Nothing here reaches the network: scan_store is replaced by a fixed catalogue, and
CompetitorMatchingService.find_competitors by a stand-in that records every call and
answers from a table; or, where the real search runs, names resolve from a table and
DuckDuckGo's answer is an httpx.MockTransport's (core.safe_fetch._wire_transport, as in
tests/test_duckduckgo_provider_pinning.py).
"""

import asyncio
import json
import logging
import socket
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

import services.audit.audit_orchestrator as orchestrator
from services.audit.store_scanner import ScannedProduct, ScanResult
from services.competitor_matching.providers import provider_registry
from services.competitor_matching.schemas import MatchedProduct, MatchSearchResponse, MatchStatus, SearchProvider
from services.competitor_matching.service import CompetitorMatchingService

STORE_URL = "https://www.shop.example"
EMAIL = "lead@example.com"
SECRET = "SECRET-remote-text\r\nINFO forged"
BUSY = "Competitor search is busy right now. Try again in a few minutes to compare competitor prices."
DAY_SPENT = "Competitor search has reached its limit for today. Try again tomorrow to compare competitor prices."


def product(title: str, price: float, product_type: str = "Widgets") -> ScannedProduct:
    return ScannedProduct(title=title, price=price, product_type=product_type)


def found(
    price,
    merchant: str = "Rival",
    url: str = "https://rival.example/p/1",
    domain: str = "rival.example",
) -> MatchedProduct:
    return MatchedProduct(
        title="A competitor's widget", url=url, price=price, merchant=merchant, merchant_domain=domain
    )


@pytest.fixture(autouse=True)
def search_budget(monkeypatch):
    """
    A search budget of each test's own (orchestrator._search_budget is the process's), ample
    unless the test sets another: the searches of one test spend nothing of the next one's.
    """
    budget = orchestrator._SearchBudget(per_minute=60_000, burst=1_000, per_day=1_000_000)
    monkeypatch.setattr(orchestrator, "_search_budget", budget)
    return budget


@pytest.fixture(autouse=True)
def scans_matcher():
    """The scans' own matching service, made afresh for each test: its cache holds nothing of another test's."""
    orchestrator._price_check_matcher.cache_clear()
    yield orchestrator._price_check_matcher
    orchestrator._price_check_matcher.cache_clear()


@pytest.fixture(autouse=True)
def duckduckgo(monkeypatch, scans_matcher):
    """
    The process's DuckDuckGo provider (the registry's, which every matching service uses):
    taking searches and sending them without delay, and put back as it was afterwards.
    """
    scans_matcher()  # registers the providers, if nothing has yet
    provider = provider_registry.get(SearchProvider.DUCKDUCKGO)
    monkeypatch.setattr(provider, "_blocked_until", float("-inf"))
    monkeypatch.setattr(provider, "delay", 0)
    return provider


@pytest.fixture
def catalogue(monkeypatch):
    """The products the store scan finds (a list the test fills)."""
    products: list[ScannedProduct] = []

    async def scan_store(store_url):
        return ScanResult(store_name="Shop Example", store_url=STORE_URL, platform="shopify", products=list(products))

    monkeypatch.setattr(orchestrator, "scan_store", scan_store)
    return products


@pytest.fixture
def searches(monkeypatch):
    """
    find_competitors() of the matching service: each call recorded; the answer for the
    product name searched for taken from `answers` (a list of products, a whole response,
    an exception to raise, or a coroutine function giving either), no products otherwise.
    """
    calls: list[dict] = []
    answers: dict[str, object] = {}

    async def find_competitors(service, product_name, **kwargs):
        calls.append({"product_name": product_name, **kwargs})
        answer = answers.get(product_name, [])
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer):
            answer = await answer()
        if isinstance(answer, MatchSearchResponse):
            return answer
        return MatchSearchResponse(status=MatchStatus.SUCCESS, products=list(answer))

    monkeypatch.setattr(CompetitorMatchingService, "find_competitors", find_competitors)
    return SimpleNamespace(calls=calls, answers=answers)


async def run_scan() -> list[dict]:
    return [event async for event in orchestrator.run_price_check(STORE_URL, EMAIL)]


def scout_messages(events: list[dict]) -> list[str]:
    return [event["message"] for event in events if event["agent"] == "scout"]


def report(events: list[dict]) -> dict:
    assert events[-1]["agent"] == "complete", events
    return events[-1]["data"]


def searched(searches) -> list[str]:
    return [call["product_name"] for call in searches.calls]


class TestThePricePoints:
    async def test_the_products_find_competitors_returns_become_the_price_points_of_the_report(
        self, catalogue, searches
    ):
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0, product_type="")])
        searches.answers["Blue Widget"] = [
            found(Decimal("40.00")),
            found(Decimal("55.00"), merchant="", domain="other.example", url="https://other.example/b"),
        ]

        events = await run_scan()

        assert "Found 2 competitor price points" in scout_messages(events)
        assert "Scanned 2 products · 2 competitors found · 2 price comparisons" in scout_messages(events)
        data = report(events)
        assert data["competitor_matches"] == [
            {
                "competitor_name": "rival.example",  # named after the result's host, not the provider's "Rival"
                "competitor_url": "https://rival.example/p/1",
                "product_name": "Blue Widget",
                "competitor_price": 40.0,
                "your_price": 50.0,
                "gap_percent": 25.0,
            },
            {
                "competitor_name": "other.example",
                "competitor_url": "https://other.example/b",
                "product_name": "Blue Widget",
                "competitor_price": 55.0,
                "your_price": 50.0,
                "gap_percent": -9.1,
            },
        ]
        assert data["competitors_found"] == 2
        assert [opportunity["product_name"] for opportunity in data["opportunities"]] == ["Blue Widget"]

    async def test_each_product_is_searched_by_name_type_and_price_without_the_stores_own_domain(
        self, catalogue, searches
    ):
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0, product_type="")])
        catalogue[1].currency = "GBP"  # the search looks where it is paid (BUG-685)

        await run_scan()

        assert searches.calls == [
            {
                "product_name": "Blue Widget",
                "keywords": ["Widgets"],
                "our_price": Decimal("50.0"),
                "our_currency": None,
                "max_results": 10,  # one request still; the price points are cut to 3 afterwards
                "exclude_domains": ["shop.example"],  # the scanned store's host, without www.
                "providers": [SearchProvider.DUCKDUCKGO],  # never a provider that bills by the query
            },
            {
                "product_name": "Red Widget",
                "keywords": None,
                "our_price": Decimal("20.0"),
                "our_currency": "GBP",
                "max_results": 10,
                "exclude_domains": ["shop.example"],
                "providers": [SearchProvider.DUCKDUCKGO],
            },
        ]

    async def test_the_stores_own_domain_is_excluded_without_a_trailing_dot(self, searches, monkeypatch):
        """A host typed with a trailing dot excluded none of the store's own listings ("shop.example." is in none)."""

        async def scan_store(store_url):
            return ScanResult(
                store_name="Shop Example",
                store_url="https://www.shop.example.",
                platform="shopify",
                products=[product("Blue Widget", 50.0)],
            )

        monkeypatch.setattr(orchestrator, "scan_store", scan_store)

        await run_scan()

        assert [call["exclude_domains"] for call in searches.calls] == [["shop.example"]]

    async def test_only_the_five_most_expensive_products_are_searched(self, catalogue, searches):
        catalogue.extend(product(f"Product {price}", float(price)) for price in (5, 70, 10, 60, 20, 50, 30))

        await run_scan()

        assert searched(searches) == [
            "Product 70",
            "Product 60",
            "Product 50",
            "Product 30",
            "Product 20",
        ]

    @pytest.mark.parametrize(
        "price",
        [None, Decimal("0"), Decimal("-5"), Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"), "12.50"],
    )
    async def test_a_product_found_without_a_usable_price_is_no_price_point(self, catalogue, searches, price):
        catalogue.append(product("Blue Widget", 50.0))
        searches.answers["Blue Widget"] = [found(price), found(Decimal("45"))]

        events = await run_scan()

        assert [match["competitor_price"] for match in report(events)["competitor_matches"]] == [45.0]

    @pytest.mark.parametrize(
        "url",
        [
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "https://user@rival.example/p/1",
            "https://rival.example/p 1",
            "//rival.example/p/1",
            "https://rival.example/" + "p" * 2048,
        ],
    )
    async def test_a_link_no_browser_should_be_handed_is_dropped_and_the_price_kept(self, catalogue, searches, url):
        catalogue.append(product("Blue Widget", 50.0))
        searches.answers["Blue Widget"] = [found(Decimal("40"), url=url)]

        events = await run_scan()

        assert [(m["competitor_url"], m["competitor_price"]) for m in report(events)["competitor_matches"]] == [
            ("", 40.0)
        ]


class TestWhichResultsBecomePricePoints:
    async def test_at_most_three_price_points_are_kept_per_product(self, catalogue, searches):
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0)])
        searches.answers["Blue Widget"] = [
            found(Decimal(price), url=f"https://rival{i}.example/p") for i, price in enumerate(("41", "42", "43", "44"))
        ]
        searches.answers["Red Widget"] = [found(Decimal("21"))]

        events = await run_scan()

        matches = report(events)["competitor_matches"]
        assert [(m["product_name"], m["competitor_price"]) for m in matches] == [
            ("Blue Widget", 41.0),
            ("Blue Widget", 42.0),
            ("Blue Widget", 43.0),
            ("Red Widget", 21.0),
        ]

    async def test_a_price_in_another_currency_is_none_when_both_are_known(self, catalogue, searches):
        """BUG-625: 45 euros beside 50 dollars read "11% above the market"."""
        in_dollars, unknown = product("Blue Widget", 50.0), product("Red Widget", 50.0)
        in_dollars.currency = "USD"
        catalogue.extend([in_dollars, unknown])
        for title in ("Blue Widget", "Red Widget"):
            searches.answers[title] = [
                found(Decimal(price), url=f"https://rival{price}.example/p") for price in ("45", "46", "47")
            ]
            for result, currency in zip(searches.answers[title], ("EUR", "USD", ""), strict=True):
                result.currency = currency

        matches = report(await run_scan())["competitor_matches"]

        assert [(m["product_name"], m["competitor_price"]) for m in matches] == [
            ("Blue Widget", 46.0),
            ("Blue Widget", 47.0),
            *[("Red Widget", price) for price in (45.0, 46.0, 47.0)],
        ]

    async def test_the_three_are_counted_among_the_results_with_a_usable_price(self, catalogue, searches):
        """A result without a price, or with one too far from the product's, takes none of the three places."""
        catalogue.append(product("Blue Widget", 50.0))
        searches.answers["Blue Widget"] = [
            found(None, url="https://amazon.example/p"),
            found(Decimal("5"), url="https://shipping.example/p"),  # "free shipping over $5"
            found(Decimal("44.99"), url="https://walmart.example/p"),
            found(Decimal("47"), url="https://target.example/p"),
            found(Decimal("48"), url="https://kohls.example/p"),
            found(Decimal("49"), url="https://macys.example/p"),
        ]

        events = await run_scan()

        assert [(m["competitor_name"], m["competitor_price"]) for m in report(events)["competitor_matches"]] == [
            ("walmart.example", 44.99),
            ("target.example", 47.0),
            ("kohls.example", 48.0),
        ]

    async def test_a_price_far_from_the_products_own_is_no_price_point(self, catalogue, searches):
        """A snippet's first "$N" can be a shipping threshold: $35 against a $120 product was published as +243%."""
        catalogue.append(product("Blue Widget", 120.0))
        searches.answers["Blue Widget"] = [found(Decimal("35"))]  # "Free shipping on orders over $35"

        events = await run_scan()

        data = report(events)
        assert data["competitor_matches"] == []
        assert data["opportunities"] == []
        assert data["confidence"] == 30.0
        assert "Found 0 competitor price points" in scout_messages(events)

    @pytest.mark.parametrize(
        ("price", "kept"),
        [("39.99", False), ("40", True), ("110", True), ("120", True), ("360", True), ("360.01", False)],
    )
    async def test_a_price_is_kept_from_a_third_of_the_products_to_three_times_it(
        self, catalogue, searches, price, kept
    ):
        catalogue.append(product("Blue Widget", 120.0))
        searches.answers["Blue Widget"] = [found(Decimal(price))]

        events = await run_scan()

        assert [m["competitor_price"] for m in report(events)["competitor_matches"]] == ([float(price)] if kept else [])


class TestCompetitorNames:
    async def test_competitors_on_brand_subdomains_are_told_apart(self, catalogue, searches):
        """The provider names an unknown domain after its first label: both were "Shop", counted as one competitor."""
        catalogue.append(product("Blue Widget", 100.0))
        searches.answers["Blue Widget"] = [
            found(
                Decimal("98"),
                merchant="Shop",
                url="https://shop.lululemon.example/p/1",
                domain="shop.lululemon.example",
            ),
            found(Decimal("110"), merchant="Shop", url="https://shop.nike.example/p/2", domain="shop.nike.example"),
        ]

        events = await run_scan()

        data = report(events)
        assert [m["competitor_name"] for m in data["competitor_matches"]] == [
            "shop.lululemon.example",
            "shop.nike.example",
        ]
        assert "Scanned 1 products · 2 competitors found · 2 price comparisons" in scout_messages(events)
        assert data["competitors_found"] == 2

    async def test_a_user_part_does_not_name_the_competitor(self, catalogue, searches):
        catalogue.append(product("Blue Widget", 50.0))
        searches.answers["Blue Widget"] = [
            found(
                Decimal("40"),
                merchant="Amazon",  # what the provider made of "amazon.com@evil.example"
                url="http://amazon.com@evil.example/p",
                domain="amazon.com@evil.example",
            )
        ]

        events = await run_scan()

        [match] = report(events)["competitor_matches"]
        assert (match["competitor_name"], match["competitor_url"]) == ("evil.example", "")

    @pytest.mark.parametrize(
        ("url", "name"),
        [
            ("https://www.walmart.com/ip/1", "Walmart"),
            ("https://smile.amazon.com/dp/1", "Amazon"),  # a subdomain of a known merchant's domain
            ("https://WWW.Target.com./p/1", "Target"),
            ("https://www.amazon.co.uk/dp/1", "Amazon UK"),
            ("https://www.rival.example/p/1", "rival.example"),
            ("https://ri\x1bval.example/p/1", "ri val.example"),  # made printable
            ("javascript:alert(1)", "Unknown"),  # no host
        ],
    )
    async def test_the_name_is_the_known_merchants_or_the_host(self, catalogue, searches, url, name):
        catalogue.append(product("Blue Widget", 50.0))
        searches.answers["Blue Widget"] = [found(Decimal("40"), merchant="Shop\r\nINFO forged", url=url)]

        events = await run_scan()

        assert [m["competitor_name"] for m in report(events)["competitor_matches"]] == [name]


class TestWhatTheSearchIsGiven:
    async def test_the_stores_text_is_searched_for_as_printable_text(self, catalogue, searches):
        """The matching service logs the name it is given unquoted: no line break, escape or format character reaches it."""
        catalogue.append(product("Blue\x1b[2J Widget\r\nINFO forged line‮", 50.0, product_type="Wid\x00gets\n"))
        searches.answers["Blue [2J Widget INFO forged line"] = [found(Decimal("40"), merchant="Rival\nINFO forged")]

        events = await run_scan()

        [call] = searches.calls
        assert (call["product_name"], call["keywords"]) == ("Blue [2J Widget INFO forged line", ["Wid gets"])
        [match] = report(events)["competitor_matches"]
        assert match["competitor_name"] == "rival.example"  # the merchant text the provider gave is not used
        assert match["product_name"] == "Blue\x1b[2J Widget\r\nINFO forged line‮"  # the store's own title, as scanned

    async def test_a_product_whose_title_has_nothing_printable_is_not_searched(self, catalogue, searches):
        catalogue.extend([product("\x1b\r\n​", 50.0), product("Red Widget", 20.0)])

        await run_scan()

        assert searched(searches) == ["Red Widget"]


class TestFailures:
    async def test_a_failed_search_is_skipped_and_its_text_reaches_neither_the_stream_nor_a_log_line(
        self, catalogue, searches, caplog
    ):
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0)])
        searches.answers["Blue Widget"] = RuntimeError(SECRET)
        searches.answers["Red Widget"] = [found(Decimal("25"))]

        with caplog.at_level(logging.DEBUG, logger=orchestrator.__name__):
            events = await run_scan()

        assert "Found 1 competitor price points" in scout_messages(events)
        assert [match["product_name"] for match in report(events)["competitor_matches"]] == ["Red Widget"]
        assert "SECRET" not in json.dumps(events)
        lines = [record.getMessage() for record in caplog.records if record.name == orchestrator.__name__]
        assert "Scout: match failed for 'Blue Widget': RuntimeError" in lines
        assert "SECRET" not in "\n".join(lines)
        assert all(line.isprintable() for line in lines), lines

    async def test_a_timeout_raised_by_the_search_itself_skips_only_that_product(self, catalogue, searches):
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0)])
        searches.answers["Blue Widget"] = TimeoutError("a provider's own timeout")
        searches.answers["Red Widget"] = [found(Decimal("25"))]

        events = await run_scan()

        assert searched(searches) == ["Blue Widget", "Red Widget"]
        assert [match["product_name"] for match in report(events)["competitor_matches"]] == ["Red Widget"]

    async def test_the_searches_share_one_deadline_and_keep_what_was_found(self, catalogue, searches, monkeypatch):
        monkeypatch.setattr(orchestrator, "COMPETITOR_SEARCH_DEADLINE_SECONDS", 0.5)
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0), product("Green Widget", 10.0)])

        async def never_in_time():
            await asyncio.sleep(60)
            return [found(Decimal("1"))]

        searches.answers["Blue Widget"] = [found(Decimal("40"))]
        searches.answers["Red Widget"] = never_in_time

        started = time.monotonic()
        events = await run_scan()

        assert time.monotonic() - started < 10
        assert searched(searches) == ["Blue Widget", "Red Widget"]  # not Green
        assert [match["product_name"] for match in report(events)["competitor_matches"]] == ["Blue Widget"]
        assert "Found 1 competitor price points" in scout_messages(events)  # the deadline, not a refusal


class TestTheSearchesOfAllScans:
    """Anyone can start scans: the process searches DuckDuckGo two at a time, within a budget, and stops when refused."""

    async def test_the_scans_search_at_most_two_at_a_time(self, catalogue, searches):
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0), product("Green Widget", 10.0)])
        in_flight = most = 0

        async def slowly():
            nonlocal in_flight, most
            in_flight += 1
            most = max(most, in_flight)
            await asyncio.sleep(0.05)
            in_flight -= 1
            return [found(Decimal("19"))]

        for name in ("Blue Widget", "Red Widget", "Green Widget"):
            searches.answers[name] = slowly

        scans = await asyncio.gather(*(run_scan() for _ in range(5)))

        assert len(searches.calls) == 15  # every product of every scan was searched
        assert most == orchestrator.MAX_CONCURRENT_COMPETITOR_SEARCHES == 2
        assert all("Found 3 competitor price points" in scout_messages(events) for events in scans)

    async def test_once_the_days_searches_are_spent_none_is_made_and_the_stream_says_so(
        self, catalogue, searches, monkeypatch
    ):
        """
        Not "busy, try again in a few minutes" (what the stream said until 2026-12-11): no
        search starts before the UTC day ends, and a visitor who followed that advice spent
        their scans on the same message for up to a day.
        """
        monkeypatch.setattr(
            orchestrator, "_search_budget", orchestrator._SearchBudget(per_minute=60_000, burst=1_000, per_day=2)
        )
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0), product("Green Widget", 10.0)])
        searches.answers["Blue Widget"] = [found(Decimal("40"))]

        first = await run_scan()
        second = await run_scan()

        assert searched(searches) == ["Blue Widget", "Red Widget"]  # two in the day, both in the first scan
        assert (
            "Found 1 competitor price points (competitor search has reached its limit for today:"
            " not every product was searched)" in scout_messages(first)
        )
        assert DAY_SPENT in scout_messages(second)
        assert BUSY not in scout_messages(second)
        assert not any(message.startswith("Found 0") for message in scout_messages(second))
        assert report(second)["competitor_matches"] == []
        assert [event["agent"] for event in second if event["status"] == "done"] == [
            "scout",
            "analyst",
            "strategist",
            "complete",
        ]

    async def test_the_next_utc_day_the_searches_start_again(self, catalogue, searches, monkeypatch):
        monkeypatch.setattr(
            orchestrator, "_search_budget", orchestrator._SearchBudget(per_minute=60_000, burst=1_000, per_day=1)
        )
        catalogue.append(product("Blue Widget", 50.0))
        searches.answers["Blue Widget"] = [found(Decimal("40"))]

        today = await run_scan()
        still_today = await run_scan()
        tomorrow = time.time() + 86_400
        monkeypatch.setattr(orchestrator.time, "time", lambda: tomorrow)
        next_day = await run_scan()

        assert searched(searches) == ["Blue Widget", "Blue Widget"]
        assert "Found 1 competitor price points" in scout_messages(today)
        assert DAY_SPENT in scout_messages(still_today)
        assert "Found 1 competitor price points" in scout_messages(next_day)

    async def test_while_duckduckgo_cools_down_once_the_days_searches_are_spent_the_day_is_what_is_said(
        self, catalogue, searches, duckduckgo, monkeypatch
    ):
        """Trying again in a few minutes, after the cooldown, would meet the day's limit."""
        budget = orchestrator._SearchBudget(per_minute=60_000, burst=1_000, per_day=1)
        assert budget.reserve(within=1.0) == 0.0  # the day's one search, made by another scan
        monkeypatch.setattr(orchestrator, "_search_budget", budget)
        monkeypatch.setattr(duckduckgo, "_blocked_until", time.monotonic() + 60)
        catalogue.append(product("Blue Widget", 50.0))

        events = await run_scan()

        assert searches.calls == []
        assert DAY_SPENT in scout_messages(events)

    def test_the_budget_knows_when_the_days_searches_are_spent(self, monkeypatch):
        budget = orchestrator._SearchBudget(per_minute=60_000, burst=1_000, per_day=2)

        assert budget.spent_today() is False
        assert budget.reserve(within=1.0) == 0.0
        assert budget.spent_today() is False
        assert budget.reserve(within=1.0) == 0.0
        assert budget.spent_today() is True
        assert budget.reserve(within=1.0) is None
        tomorrow = time.time() + 86_400
        monkeypatch.setattr(orchestrator.time, "time", lambda: tomorrow)
        assert budget.spent_today() is False  # a new UTC day, before anything was reserved in it
        assert budget.reserve(within=1.0) == 0.0

    def test_a_turn_past_the_deadline_does_not_spend_the_day(self):
        """Refused because the next turn is too far off: busy for a few minutes, not for the day."""
        budget = orchestrator._SearchBudget(per_minute=1, burst=1, per_day=100)

        assert budget.reserve(within=1.0) == 0.0
        assert budget.reserve(within=1.0) is None
        assert budget.spent_today() is False

    async def test_a_search_waits_for_its_turn_in_the_budget_inside_the_deadline(
        self, catalogue, searches, monkeypatch
    ):
        monkeypatch.setattr(
            orchestrator, "_search_budget", orchestrator._SearchBudget(per_minute=300, burst=1, per_day=100)
        )  # one search, then one every 0.2 s
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0), product("Green Widget", 10.0)])

        started = time.monotonic()
        events = await run_scan()

        assert searched(searches) == ["Blue Widget", "Red Widget", "Green Widget"]
        assert time.monotonic() - started >= 0.35  # the second and the third waited for their turns
        assert "Found 0 competitor price points" in scout_messages(events)

    async def test_a_search_whose_turn_would_come_after_the_deadline_is_not_made(
        self, catalogue, searches, monkeypatch
    ):
        monkeypatch.setattr(
            orchestrator, "_search_budget", orchestrator._SearchBudget(per_minute=1, burst=1, per_day=100)
        )  # one search, then the next in a minute
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0)])
        searches.answers["Blue Widget"] = [found(Decimal("40"))]

        started = time.monotonic()
        events = await run_scan()

        assert time.monotonic() - started < 5  # refused at once, not waited for until the deadline
        assert searched(searches) == ["Blue Widget"]
        assert (
            "Found 1 competitor price points (competitor search is busy: not every product was searched)"
            in scout_messages(events)
        )

    async def test_while_duckduckgo_refuses_searches_none_is_made_or_counted(
        self, catalogue, searches, duckduckgo, search_budget, monkeypatch
    ):
        monkeypatch.setattr(duckduckgo, "_blocked_until", time.monotonic() + 60)  # it refused one a moment ago
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0)])

        events = await run_scan()

        assert searches.calls == []
        assert BUSY in scout_messages(events)
        assert search_budget._spent_today == 0

    async def test_a_search_duckduckgo_refuses_ends_the_searching(self, catalogue, searches, duckduckgo, monkeypatch):
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0), product("Green Widget", 10.0)])

        async def refused():
            monkeypatch.setattr(duckduckgo, "_blocked_until", time.monotonic() + 60)  # what a 403 does to the provider
            return MatchSearchResponse(
                status=MatchStatus.FAILED, providers_failed=["duckduckgo: Blocked by DuckDuckGo"]
            )

        searches.answers["Blue Widget"] = [found(Decimal("40"))]
        searches.answers["Red Widget"] = refused

        events = await run_scan()

        assert searched(searches) == ["Blue Widget", "Red Widget"]  # not Green
        assert (
            "Found 1 competitor price points (competitor search is busy: not every product was searched)"
            in scout_messages(events)
        )

    async def test_a_scan_that_waits_past_its_deadline_for_a_place_says_the_search_is_busy(
        self, catalogue, searches, monkeypatch
    ):
        monkeypatch.setattr(orchestrator, "COMPETITOR_SEARCH_DEADLINE_SECONDS", 0.3)
        catalogue.append(product("Blue Widget", 50.0))
        places = orchestrator._search_slots.get()

        async with places, places:  # both held by the searches of other scans
            events = await run_scan()

        assert searches.calls == []
        assert BUSY in scout_messages(events)


# ── The real search, on a stand-in network ────────────────────────────

PUBLIC = "93.184.216.34"


def ddg_link(url: str) -> str:
    """A result link as DuckDuckGo's page has it: its redirect, with the target encoded once."""
    from urllib.parse import quote

    return f"//duckduckgo.com/l/?uddg={quote(url, safe='')}&amp;rut=0123abcd"


# A search for the store's exact title lists its own pages first, then a result without a price.
RESULTS_PAGE = "\n".join(
    f'<div class="result"><h2 class="result__title"><a class="result__a" href="{ddg_link(url)}">{title}</a></h2>'
    f'<a class="result__snippet">{snippet}</a></div>'
    for url, title, snippet in [
        ("https://shop.example/products/blue-widget", "Blue Widget - Shop Example", "Blue Widget $45.00 Widgets"),
        ("https://www.shop.example/collections/widgets", "Widgets - Shop Example", "Widgets from $45.00"),
        ("https://www.amazon.com/Blue-Widget/dp/B0", "Blue Widget - Amazon.com", "Blue Widget Widgets, in stock"),
        ("https://www.walmart.com/ip/Blue-Widget/1", "Blue Widget - Walmart.com", "Blue Widget Widgets $44.99"),
        ("https://www.target.com/p/blue-widget/-/A-1", "Blue Widget - Target", "Blue Widget Widgets $47.00"),
    ]
)


@pytest.fixture
def ddg_network():
    """html.duckduckgo.com resolves to a public address and answers RESULTS_PAGE; nothing else resolves. Every request is recorded."""
    requests: list[httpx.Request] = []

    def getaddrinfo(host, *args, **kwargs):
        if host != "html.duckduckgo.com":
            raise socket.gaierror(socket.EAI_NONAME, "no such host in this test")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, 0))]

    async def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, text=RESULTS_PAGE, headers={"Content-Type": "text/html"})

    with (
        patch("core.safe_fetch._wire_transport", side_effect=lambda verify: httpx.MockTransport(handle)),
        patch("core.url_validation.socket.getaddrinfo", side_effect=getaddrinfo),
    ):
        yield requests


HTML = {"Content-Type": "text/html"}
# The page DuckDuckGo answers a client it throttles with (as a 202, or a 200): no results markup.
CHALLENGE_PAGE = (
    '<html><body><div class="anomaly-modal__mask"><div class="anomaly-modal__modal">'
    '<div class="anomaly-modal__title">Unfortunately, bots use DuckDuckGo too.</div>'
    '<form id="challenge-form" action="//duckduckgo.com/anomaly.js?sv=html" method="POST">'
    '<input type="hidden" name="challenge" value="0123"></form></div></div></body></html>'
)


def results_page() -> httpx.Response:
    return httpx.Response(200, text=RESULTS_PAGE, headers=HTML)


@pytest.fixture
def ddg_answers():
    """
    As ddg_network, but DuckDuckGo answers each request with the next of `answers` (each a
    function giving an httpx.Response), the last one repeating. Every request is recorded.
    """
    state = SimpleNamespace(requests=[], answers=[])

    def getaddrinfo(host, *args, **kwargs):
        if host != "html.duckduckgo.com":
            raise socket.gaierror(socket.EAI_NONAME, "no such host in this test")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, 0))]

    async def handle(request: httpx.Request) -> httpx.Response:
        state.requests.append(request)
        answer = state.answers.pop(0) if len(state.answers) > 1 else state.answers[0]
        return answer()

    with (
        patch("core.safe_fetch._wire_transport", side_effect=lambda verify: httpx.MockTransport(handle)),
        patch("core.url_validation.socket.getaddrinfo", side_effect=getaddrinfo),
    ):
        yield state


REFUSALS = {
    "403": lambda: httpx.Response(403, text="Forbidden"),
    "429": lambda: httpx.Response(429, text="Too Many Requests"),
    "challenge page as a 202": lambda: httpx.Response(202, text=CHALLENGE_PAGE, headers=HTML),
    "challenge page as a 200": lambda: httpx.Response(200, text=CHALLENGE_PAGE, headers=HTML),
}


class TestARealRefusal:
    """
    DuckDuckGo refusing the real provider's request, end to end: the provider stops sending
    (its cooldown), the scan stops searching, and the stream says the search is busy. The
    tests above stand in for find_competitors() and set the provider's cooldown by hand.
    """

    @pytest.mark.parametrize("refusal", REFUSALS.values(), ids=REFUSALS.keys())
    async def test_a_refused_search_ends_the_searching_and_the_stream_says_so(
        self, ddg_answers, catalogue, duckduckgo, refusal
    ):
        ddg_answers.answers.append(refusal)
        catalogue.extend([product("Blue Widget", 45.0), product("Red Widget", 44.0)])

        events = await run_scan()

        assert len(ddg_answers.requests) == 1  # Red Widget's search was never sent
        assert duckduckgo.is_blocked()  # the registry's provider: the one every matching service uses
        assert BUSY in scout_messages(events)
        assert not any(message.startswith("Found 0") for message in scout_messages(events))
        assert report(events)["competitor_matches"] == []

    async def test_a_refusal_after_a_results_page_keeps_what_was_found(self, ddg_answers, catalogue, duckduckgo):
        ddg_answers.answers.extend([results_page, REFUSALS["403"]])
        catalogue.extend([product("Blue Widget", 45.0), product("Red Widget", 44.0), product("Green Widget", 43.0)])

        events = await run_scan()

        assert len(ddg_answers.requests) == 2  # Green Widget's search was never sent
        assert duckduckgo.is_blocked()
        assert (
            "Found 2 competitor price points (competitor search is busy: not every product was searched)"
            in scout_messages(events)
        )
        assert sorted(m["competitor_name"] for m in report(events)["competitor_matches"]) == ["Target", "Walmart"]

    async def test_a_scan_during_the_cooldown_sends_nothing(self, ddg_answers, catalogue, duckduckgo):
        ddg_answers.answers.append(REFUSALS["challenge page as a 200"])
        catalogue.append(product("Blue Widget", 45.0))

        first = await run_scan()
        second = await run_scan()

        assert len(ddg_answers.requests) == 1
        assert BUSY in scout_messages(first)
        assert BUSY in scout_messages(second)


class TestTheRealSearch:
    async def test_the_priced_results_after_the_stores_own_pages_become_price_points(self, ddg_network, catalogue):
        """With 3 results asked for, the store's two pages and Amazon's (no price) used them all: 0 price points."""
        catalogue.append(product("Blue Widget", 45.0))

        events = await run_scan()

        assert sorted((m["competitor_name"], m["competitor_price"]) for m in report(events)["competitor_matches"]) == [
            ("Target", 47.0),
            ("Walmart", 44.99),
        ]
        assert len(ddg_network) == 1  # one request for the product, as before

    async def test_the_scans_fill_a_cache_of_their_own_not_the_merchants(self, ddg_network, catalogue, scans_matcher):
        """The merchants' cache holds answers SerpAPI and Google Custom Search were paid for: scans pushed them out."""
        from services.competitor_matching.service import competitor_matching_service

        merchants_cache = dict(competitor_matching_service._cache)
        catalogue.append(product("Blue Widget", 45.0))

        first = await run_scan()
        second = await run_scan()

        assert competitor_matching_service._cache == merchants_cache
        assert scans_matcher() is not competitor_matching_service
        assert len(scans_matcher()._cache) == 1
        assert len(ddg_network) == 1  # the second scan was answered from the scans' cache
        assert report(first)["competitor_matches"] == report(second)["competitor_matches"] != []
