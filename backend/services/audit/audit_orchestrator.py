"""
Audit Orchestrator — coordinates the 3-agent Price Check pipeline.

Yields SSEEvent dicts as each step completes, enabling real-time
streaming to the frontend via Server-Sent Events.

Agent pipeline:
  Scout      → scan store, find competitors, scrape competitor prices
  Analyst    → search social mentions, analyse sentiment, detect trends
  Strategist → generate pricing recommendations, estimate revenue impact

Each agent is wrapped in try/except so a failure in one (e.g. Reddit
is down) degrades gracefully instead of killing the whole scan.

SECURITY (2026-12-01): the caller is anonymous, so the stream carries fixed messages
only, never exception text; and text that came from the caller or from the scanned
store (titles, the store name) is logged quoted (%r), never raw, and an exception by its
type (BUG-711).

FIXED (2026-12-10): BUG-322. The Scout step awaited CompetitorMatchingService.search(),
which does not exist: the AttributeError was swallowed and every Price Check ran without a
single competitor price. It now calls find_competitors() and turns the products found with
a usable price into CompetitorMatch price points (_find_competitor_prices). It searches
DuckDuckGo alone: the stream is public, and the other providers (SerpAPI, Google Custom
Search) bill by the query, so any visitor could spend those credits. The matching service and its
providers log the name and keywords they are given as they are, so they are given the
store's text made printable (_printable), never raw; the searches of one scan share one
deadline (COMPETITOR_SEARCH_DEADLINE_SECONDS).

FIXED (2026-12-10), the same step, once it searched:
  * anyone can start scans, and DuckDuckGo throttles a server that searches too often,
    after which every search from it fails, the merchants' included: the whole process
    makes at most MAX_CONCURRENT_COMPETITOR_SEARCHES searches at once, and starts them
    within a budget (_SearchBudget: COMPETITOR_SEARCHES_PER_MINUTE, at most
    COMPETITOR_SEARCHES_PER_DAY a day), both waited for inside the scan's deadline. When
    the budget, or DuckDuckGo itself, refuses (the provider stops sending for a while after
    a refusal), the step stops searching and the stream says so (COMPETITOR_SEARCH_BUSY),
    where it said "Found 0 competitor price points";
  * the scans have a matching service of their own (_price_check_matcher), and with it a
    cache of their own: theirs filled the merchants', pushing out answers that SerpAPI
    and Google Custom Search had been paid for;
  * a search asks for SEARCH_RESULTS_REQUESTED results (still one request) and keeps at
    most RESULTS_PER_PRODUCT price points: it asked for 3, and the store's own pages and
    results without a price used them up;
  * a price is kept only within PLAUSIBLE_PRICE_FACTOR of the product's own: it is the
    first "$N" of a search snippet, as often a shipping threshold as a price;
  * the competitor is named after the result's host (_competitor_name), not the
    provider's merchant name: for an unknown domain that was its first label, "Shop" for
    shop.lululemon.com and shop.nike.com alike (counted as one competitor), and the user
    part of "http://amazon.com@evil.example/" named it Amazon;
  * the store's own domain is excluded without a trailing dot (_own_domain).

FIXED (2026-12-11):
  * BUG-389. The Analyst step imported RedditService from services.ingestion.reddit_service,
    which defines none: every scan said "Social analysis unavailable" and no report had
    social sentiment. It now asks the collector that exists (get_reddit_collector().collect(),
    in _find_social_mentions): only when the settings hold Reddit credentials (without them
    the collector makes its mentions up); with PRAW's blocking work in worker threads
    (BUG-250); within a deadline of its own (SOCIAL_SEARCH_DEADLINE_SECONDS); one at a time
    and within a budget of its own for the whole process (_social_budget), as the
    competitor searches are. At most MAX_SOCIAL_MENTIONS_ANALYSED mentions are analysed, by
    the step's analyser (services/sentiment_analyzer.py, VADER: no AI call), the trend read
    from the oldest mention to the newest;
  * once the day's competitor searches are spent the stream says so
    (COMPETITOR_SEARCH_DAY_SPENT): it said "busy, try again in a few minutes" until the UTC
    day ended;
  * pricecheck-r2rev-2. A Reddit failure (refused or placeholder credentials, a 401/403/429,
    an outage) read as "Found 0 social mentions", and the collector print()ed it to stdout
    only. The collector now logs each failed search (its type and HTTP status) and raises
    RedditSearchError when a search failed and none found a mention (2026-12-14: until
    then only when every search failed, so one failed search among others that found
    nothing still read as "Found 0"), and the stream says SOCIAL_SCAN_ISSUE; the
    credential check is reddit_service.reddit_configured(), which takes no placeholder
    (DEVELOPER_SETUP.md's "your-reddit-client-id" passed). The client no longer asks PyPI
    for a newer PRAW and uses settings.REDDIT_USER_AGENT.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from core import safe_fetch
from schemas.price_check import (
    CompetitorMatch,
    PriceCheckOpportunity,
)
from services.audit.report_generator import (
    CompetitorData,
    RecommendationData,
    SentimentData,
    generate_report,
)
from services.audit.store_scanner import SCAN_FAILED, ScannedProduct, scan_store
from services.price_text import can_be_compared

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from services.competitor_matching.schemas import MatchedProduct
    from services.competitor_matching.service import CompetitorMatchingService
    from services.ingestion.base import CollectedMention

logger = logging.getLogger(__name__)

# ── Competitor discovery (Scout, step 2) ──────────────────────────────

# Each search goes to DuckDuckGo alone (_find_competitor_prices), one product after the
# other, from this public stream: these bound how many searches a scan makes and how long
# they may take together.
PRODUCTS_SEARCHED = 5  # the most expensive products
# Asked of each search: still one DuckDuckGo request (its page holds about this many). The
# store's own pages, which a search for its exact title tends to list first, and results
# without a price are dropped before RESULTS_PER_PRODUCT are kept, not after.
SEARCH_RESULTS_REQUESTED = 10
RESULTS_PER_PRODUCT = 3  # price points kept per product
COMPETITOR_SEARCH_DEADLINE_SECONDS = 45.0  # every search of one scan; the price points found by then are kept
MAX_SEARCH_TEXT_LENGTH = 200  # a title or product type, as it is searched for (the scanner keeps up to 500)
MAX_COMPETITOR_NAME_LENGTH = 100
MAX_LINK_LENGTH = 2048
# A price read from a search result is the first "$N" of its snippet, as often a shipping
# threshold ("free shipping over $35") or a discount as the price. A competitor's price is
# kept only from a third of the product's own price to three times it: further off, it is
# far likelier a misread than a rival, and it would be published as a confident opportunity.
PLAUSIBLE_PRICE_FACTOR = 3.0

# Bounds on the DuckDuckGo searches of all the scans in this process together (the API runs
# one worker, start.sh). DuckDuckGo throttles a server that searches too often (403, 429, a
# challenge page), and then every search from that address fails until it lets go, the
# merchants' searches included (the same provider, the same address). Anyone can start
# scans, ten an hour per address, from as many addresses as they hold. So:
# - at most 2 at a time: the provider sends a request at most once a second anyway
#   (DuckDuckGoProvider's delay); more would queue there, holding up every other scan;
MAX_CONCURRENT_COMPETITOR_SEARCHES = 2
# - 20 a minute on average, a third of what that spacing allows, which leaves room for the
#   merchants' searches; up to 5 at once, so one scan's searches need not wait;
COMPETITOR_SEARCHES_PER_MINUTE = 20
COMPETITOR_SEARCH_BURST = 5
# - 1,000 a day (UTC), about 200 scans: a flood from many addresses costs DuckDuckGo a
#   small, fixed number of requests a day, not 20 a minute around the clock (28,800). Past
#   it, scans run without competitor prices (and say so: COMPETITOR_SEARCH_DAY_SPENT) until the day ends.
COMPETITOR_SEARCHES_PER_DAY = 1_000
# Said in the stream when the budget or DuckDuckGo refused a search, and nothing was found:
# a fixed text, in place of "Found 0 competitor price points".
COMPETITOR_SEARCH_BUSY = "Competitor search is busy right now. Try again in a few minutes to compare competitor prices."
# The same when some products were searched before it refused.
COMPETITOR_SEARCH_CUT_SHORT = (
    "Found {count} competitor price points (competitor search is busy: not every product was searched)"
)
# Said instead when today's searches are spent (COMPETITOR_SEARCHES_PER_DAY): none starts
# before the UTC day ends, and "in a few minutes" sent visitors back to the same answer,
# spending their scans, for up to a day.
COMPETITOR_SEARCH_DAY_SPENT = (
    "Competitor search has reached its limit for today. Try again tomorrow to compare competitor prices."
)
COMPETITOR_SEARCH_CUT_SHORT_FOR_TODAY = (
    "Found {count} competitor price points"
    " (competitor search has reached its limit for today: not every product was searched)"
)

# ── Social mentions (Analyst) ─────────────────────────────────────────

# The Analyst searches Reddit (services/ingestion/reddit_service.py, through PRAW) for the
# store's name and its products' titles, from this public stream: these bound what one scan
# asks for and reads, and how long it may take.
SOCIAL_SEARCH_TERMS = 4  # the store's name and the first three titles, as the step always meant
SOCIAL_MENTIONS_PER_TERM = 10  # asked of Reddit for each term: one request each
MAX_SOCIAL_MENTIONS_ANALYSED = 25
MAX_MENTION_TEXT_ANALYSED = 1_000  # characters of a mention the sentiment analyser reads (a post can hold 40,000)
MAX_TOP_MENTION_LENGTH = 150  # a mention quoted in the report
# All of one scan's social search: waiting for its place and its turn, making the client,
# the requests. The search under way then is given up, and the scan goes on without it (a
# thread cannot be stopped: the request it is in ends on PRAW's own timeout, 16 s, and no
# other is started).
SOCIAL_SEARCH_DEADLINE_SECONDS = 15.0
# Bounds on the Reddit searches of all the scans in this process together. The Reddit API
# allows the application's credentials 100 requests a minute, the merchants' social
# ingestion's included (the same settings; it has a budget of its own, 30 searches a
# minute: INGESTION_SEARCHES_PER_MINUTE in workers/tasks/ingestion_tasks.py), and anyone
# can start scans. One scan's social search is up to SOCIAL_SEARCH_TERMS requests, and one
# for the token of a client of its own (PRAW's clients are not thread-safe). So:
# - one at a time: each holds a worker thread while Reddit answers;
MAX_CONCURRENT_SOCIAL_SEARCHES = 1
# - 4 a minute on average (at most 20 requests, a fifth of the allowance; with the
#   ingestion's, half of it), up to 2 at once;
SOCIAL_SEARCHES_PER_MINUTE = 4
SOCIAL_SEARCH_BURST = 2
# - 200 a day (UTC): as many scans as the day's competitor searches serve.
SOCIAL_SEARCHES_PER_DAY = 200
# Said in the stream in place of the mentions found: fixed texts.
SOCIAL_ANALYSIS_UNAVAILABLE = "Social analysis unavailable — skipping"  # no Reddit credentials, or no collector
SOCIAL_SEARCH_BUSY = "Social search is busy right now — skipping social analysis"
SOCIAL_SEARCH_DAY_SPENT = "Social search has reached its limit for today — skipping social analysis"
SOCIAL_SCAN_ISSUE = "Social scan encountered an issue — continuing"  # also: a Reddit search failed, none found any

# An absolute http(s) URL with a host, and nothing a browser could read another way: no
# control character or space anywhere, and no user part or backslash before the path. The
# rule services/audit/store_scanner.py applies to the links it reads from a store; a
# competitor's link comes from a search provider, and is handed on to a browser the same way.
_BROWSER_URL = re.compile(r"https?://[^\x00-\x20\x7f-\x9f\\/?#@]+(?:[/?#][^\x00-\x20\x7f-\x9f]*)?", re.IGNORECASE)


def _sse(agent: str, status: str, message: str = "", data: dict | None = None) -> dict:
    """Build an SSE event dict."""
    return {"agent": agent, "status": status, "message": message, "data": data}


def _printable(text: object, limit: int) -> str:
    """
    `text` as one line of printable characters: each character that is not printable (line
    breaks, escapes, format characters) made a space, runs of spaces made one, cut to
    `limit`. "" for anything that is not text.
    """
    if not isinstance(text, str):
        return ""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())[:limit]


def _browser_link(url: object) -> str:
    """`url` if it is an http(s) URL that may be handed to a browser as it is, else ""."""
    if isinstance(url, str) and len(url) <= MAX_LINK_LENGTH and _BROWSER_URL.fullmatch(url):
        return url
    return ""


def _usable_price(value: object) -> float | None:
    """A competitor's price as a finite number above 0, or None."""
    if isinstance(value, bool) or not isinstance(value, Decimal | int | float):
        return None
    try:
        price = float(value)
    except (ValueError, OverflowError):  # a signalling NaN, an int too large for a float
        return None
    return price if math.isfinite(price) and price > 0 else None


def _own_domain(store_url: str) -> str | None:
    """The scanned store's host, without a trailing dot or "www.": its own listings are no competitor's."""
    try:
        host = urlsplit(store_url).hostname
    except ValueError:
        return None
    return (host or "").rstrip(".").removeprefix("www.") or None


def _plausible_price(price: float, own_price: float) -> bool:
    """True for a competitor's price within PLAUSIBLE_PRICE_FACTOR of the product's own (a third of it to three times it)."""
    return own_price > 0 and price * PLAUSIBLE_PRICE_FACTOR >= own_price and price <= own_price * PLAUSIBLE_PRICE_FACTOR


def _competitor_name(url: object) -> str:
    """
    Who sells at `url`, from its host alone: the known merchant's name when the host or a
    domain above it is one (services/competitor_matching/utils.py, KNOWN_MERCHANTS),
    otherwise the host itself, without "www." or a trailing dot, made printable. "" when the
    URL names no host.

    Never the user part ("http://amazon.com@evil.example/" is evil.example's), and never the
    provider's merchant name: for an unknown domain that is its first label, the same for
    two different shops ("Shop" for shop.lululemon.com and shop.nike.com), and the
    competitors are counted by name.
    """
    if not isinstance(url, str):
        return ""
    try:
        host = (urlsplit(url).hostname or "").rstrip(".").removeprefix("www.")
    except ValueError:
        return ""
    if not host:
        return ""
    from services.competitor_matching.utils import KNOWN_MERCHANTS

    labels = host.split(".")
    for i in range(len(labels) - 1):
        known = KNOWN_MERCHANTS.get(".".join(labels[i:]))
        if known:
            return known["name"]
    return _printable(host, MAX_COMPETITOR_NAME_LENGTH)


def _price_points(product: ScannedProduct, found: list[MatchedProduct]) -> list[CompetitorMatch]:
    """
    What one search for `product` found with a usable price near its own (_plausible_price),
    as price points against its price, in the order found. Not a price in another currency, when
    the store and the search result both say theirs (BUG-625).
    """
    points = []
    for item in found:
        price = _usable_price(item.price)
        if price is None or not _plausible_price(price, product.price):
            continue
        if not can_be_compared(item.currency, product.currency):
            continue
        points.append(
            CompetitorMatch(
                competitor_name=_competitor_name(item.url) or "Unknown",
                competitor_url=_browser_link(item.url),
                product_name=product.title,
                competitor_price=price,
                your_price=product.price,
                gap_percent=round(((product.price - price) / price) * 100, 1),
            )
        )
    return points


class _SearchBudget:
    """
    The competitor searches the scans of this process may start: a token bucket
    (`per_minute` a minute on average, up to `burst` at once) and at most `per_day` each UTC
    day. A search reserves its place and waits for it (reserve); a place given up is not
    given back, so a scan that gives up errs towards fewer searches, never more. A search
    the matching service answers from its cache spends a place too.
    """

    def __init__(self, per_minute: float, burst: int, per_day: int) -> None:
        self.interval = 60.0 / per_minute  # seconds per search, on average
        self.burst = burst
        self.per_day = per_day
        self._tokens = float(burst)
        self._updated = time.monotonic()
        self._day = self._today()
        self._spent_today = 0

    @staticmethod
    def _today() -> int:
        return int(time.time() // 86_400)  # the UTC day

    def reserve(self, within: float) -> float | None:
        """
        Reserve one search: the seconds to wait before it may start (0.0 for now), or None,
        reserving nothing, when it could not start within `within` seconds or today's
        searches are spent.
        """
        day = self._today()
        if day != self._day:
            self._day, self._spent_today = day, 0
        if self._spent_today >= self.per_day:
            return None
        now = time.monotonic()
        self._tokens = min(float(self.burst), self._tokens + (now - self._updated) / self.interval)
        self._updated = now
        wait = max(0.0, (1.0 - self._tokens) * self.interval)
        if wait > within:
            return None
        self._tokens -= 1.0  # below 0 while searches wait for their places: each later one waits longer
        self._spent_today += 1
        return wait

    def spent_today(self) -> bool:
        """True when today's (UTC) searches are all spent: none may start before the day ends."""
        return self._today() == self._day and self._spent_today >= self.per_day


# Process-wide, as the throttling they prevent is (see COMPETITOR_SEARCHES_PER_DAY): the
# searches in flight at once (a semaphore per event loop; the API has one), and the budget.
_search_slots = safe_fetch.FetchSlots(MAX_CONCURRENT_COMPETITOR_SEARCHES)
_search_budget = _SearchBudget(
    per_minute=COMPETITOR_SEARCHES_PER_MINUTE, burst=COMPETITOR_SEARCH_BURST, per_day=COMPETITOR_SEARCHES_PER_DAY
)
# The same for the scans' Reddit searches (see SOCIAL_SEARCHES_PER_MINUTE).
_social_slots = safe_fetch.FetchSlots(MAX_CONCURRENT_SOCIAL_SEARCHES)
_social_budget = _SearchBudget(
    per_minute=SOCIAL_SEARCHES_PER_MINUTE, burst=SOCIAL_SEARCH_BURST, per_day=SOCIAL_SEARCHES_PER_DAY
)


@functools.cache
def _price_check_matcher() -> CompetitorMatchingService:
    """
    The matching service of the scans: one of their own, made on first use. Its providers
    are the process's (the registry's), its cache is not the merchants'
    (services.competitor_matching.service.competitor_matching_service, which holds answers
    that SerpAPI and Google Custom Search were paid for): anonymous scans fill this one alone.
    """
    from services.competitor_matching.service import CompetitorMatchingService

    return CompetitorMatchingService(max_cache_size=500)


def _duckduckgo_refuses() -> bool:
    """True while the DuckDuckGo provider sends nothing: DuckDuckGo refused a search a moment ago (its cooldown)."""
    from services.competitor_matching.providers import provider_registry
    from services.competitor_matching.schemas import SearchProvider

    provider = provider_registry.get(SearchProvider.DUCKDUCKGO)
    return provider is not None and not provider.is_available()


@dataclass
class _CompetitorPrices:
    """What _find_competitor_prices found, and whether it stopped because searches were refused."""

    points: list[CompetitorMatch] = field(default_factory=list)
    busy: bool = False  # the search budget, or DuckDuckGo itself, refused a search: not every product was searched
    day_spent: bool = False  # busy, and today's searches are spent: none starts before the UTC day ends

    def message(self) -> str:
        """The stream's line about it: a fixed text, with the number of price points found."""
        if not self.busy:
            return f"Found {len(self.points)} competitor price points"
        if self.day_spent:
            if not self.points:
                return COMPETITOR_SEARCH_DAY_SPENT
            return COMPETITOR_SEARCH_CUT_SHORT_FOR_TODAY.format(count=len(self.points))
        if not self.points:
            return COMPETITOR_SEARCH_BUSY
        return COMPETITOR_SEARCH_CUT_SHORT.format(count=len(self.points))


async def _find_competitor_prices(
    matcher: CompetitorMatchingService,
    products: list[ScannedProduct],
    own_domain: str | None,
) -> _CompetitorPrices:
    """
    Competitor price points for the PRODUCTS_SEARCHED most expensive products, each searched
    for with matcher.find_competitors() on DuckDuckGo, one after the other, the store's own
    domain excluded, at most RESULTS_PER_PRODUCT points each. A search that fails is logged
    and skipped; once COMPETITOR_SEARCH_DEADLINE_SECONDS have passed, the search under way
    is given up and the price points found so far are returned.

    Each search first waits, inside that deadline, for one of the process's
    MAX_CONCURRENT_COMPETITOR_SEARCHES places and for its turn in the search budget. When
    the budget refuses it, DuckDuckGo is refusing searches, or the deadline passes before it
    could start, the searching stops there and the result is `busy`; `day_spent` too when
    today's searches are spent.

    The name and keywords searched for are the store's text made printable: the matching
    service and its providers log them as they are given (unquoted).
    """
    from services.competitor_matching.schemas import SearchProvider

    # Not every configured provider: anyone can start a scan, and SerpAPI and Google Custom
    # Search bill by the query. DuckDuckGo costs nothing.
    providers = [SearchProvider.DUCKDUCKGO]
    loop = asyncio.get_running_loop()
    give_up_at = loop.time() + COMPETITOR_SEARCH_DEADLINE_SECONDS
    exclude_domains = [own_domain] if own_domain else None
    found = _CompetitorPrices()

    for product in sorted(products, key=lambda p: p.price, reverse=True)[:PRODUCTS_SEARCHED]:
        name = _printable(product.title, MAX_SEARCH_TEXT_LENGTH)
        if not name:
            continue
        product_type = _printable(product.product_type, MAX_SEARCH_TEXT_LENGTH)
        searching = False  # waiting for a place or a turn until the search itself starts
        try:
            async with asyncio.timeout_at(give_up_at) as deadline, _search_slots.get():
                wait = None if _duckduckgo_refuses() else _search_budget.reserve(within=give_up_at - loop.time())
                if wait is None:
                    found.busy = True
                    logger.warning("Scout: competitor search refused, %d price points found", len(found.points))
                    break
                await asyncio.sleep(wait)
                searching = True
                response = await matcher.find_competitors(
                    product_name=name,
                    keywords=[product_type] if product_type else None,
                    our_price=Decimal(str(product.price)),
                    our_currency=product.currency or None,
                    max_results=SEARCH_RESULTS_REQUESTED,
                    exclude_domains=exclude_domains,
                    providers=providers,
                )
        except Exception as e:
            if isinstance(e, TimeoutError) and deadline.expired():
                found.busy = not searching  # still waiting for a place or a turn: the searches of other scans held them
                logger.warning(
                    "Scout: competitor search stopped at its deadline, %d price points found", len(found.points)
                )
                break
            # Any other failure, a timeout of the search's own included: this product is skipped.
            logger.warning("Scout: match failed for %r: %s", product.title, type(e).__name__)
            continue
        found.points.extend(_price_points(product, response.products)[:RESULTS_PER_PRODUCT])
        if not response.success and _duckduckgo_refuses():
            found.busy = True  # DuckDuckGo refused this search: the next would not be sent
            logger.warning("Scout: DuckDuckGo refused a search, %d price points found", len(found.points))
            break

    # Whatever stopped the searching, with today's searches spent none starts again before
    # the day ends: the stream says so, not "busy, try again in a few minutes".
    found.day_spent = found.busy and _search_budget.spent_today()
    return found


def _reddit_configured() -> bool:
    """
    True when the settings hold Reddit API credentials (reddit_service.reddit_configured():
    REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET, neither blank nor a placeholder such as
    .env.example's or DEVELOPER_SETUP.md's). Without them Reddit is not asked.
    """
    from services.ingestion import reddit_service

    return reddit_service.reddit_configured()


def _social_search_terms(store_name: str, products: list[ScannedProduct]) -> list[str]:
    """
    What the social search looks for: the store's name, then its products' titles in
    catalogue order, made printable (one line each, as the scan's other searches are
    given the store's text), each once whatever its case, at most SOCIAL_SEARCH_TERMS.
    """
    terms: dict[str, str] = {}
    for text in (store_name, *(p.title for p in products)):
        term = _printable(text, MAX_SEARCH_TEXT_LENGTH)
        if term and term.casefold() not in terms:
            terms[term.casefold()] = term
            if len(terms) == SOCIAL_SEARCH_TERMS:
                break
    return list(terms.values())


@dataclass
class _SocialMentions:
    """What _find_social_mentions found; or, in `skipped`, the stream's fixed text for why it found nothing."""

    mentions: list[CollectedMention] = field(default_factory=list)
    skipped: str = ""


async def _find_social_mentions(store_name: str, products: list[ScannedProduct]) -> _SocialMentions:
    """
    Reddit mentions of the store and its products (get_reddit_collector().collect()), each
    once, in the order found. Nothing is asked of Reddit, and `skipped` says why:
      * SOCIAL_ANALYSIS_UNAVAILABLE without Reddit credentials (_reddit_configured), or when
        the collector would make its mentions up all the same;
      * SOCIAL_SEARCH_BUSY when the process's one place for a social search, or a turn in
        the social budget, does not come within SOCIAL_SEARCH_DEADLINE_SECONDS; and when
        the search outlasts them (the search under way is given up);
      * SOCIAL_SEARCH_DAY_SPENT when today's social searches are spent.
    Any other failure is raised: among them reddit_service.RedditSearchError when a search
    failed (refused credentials, a 401/403/429, an outage) and none found a mention, so that
    the stream says SOCIAL_SCAN_ISSUE, not "Found 0 social mentions". A search that fails
    while others find mentions is logged by the collector (its type and HTTP status) and
    the others' are kept. After a refusal (401, 403, 429), or once Reddit's rate limit has no
    request left, the collector asks for no further term (2026-12-21): the mentions of the
    earlier ones are kept.

    PRAW is synchronous (BUG-250): the client is made in a worker thread, and the collector
    runs each search in one.
    """
    if not _reddit_configured():
        return _SocialMentions(skipped=SOCIAL_ANALYSIS_UNAVAILABLE)
    terms = _social_search_terms(store_name, products)
    if not terms:
        return _SocialMentions()

    from services.ingestion import reddit_service

    loop = asyncio.get_running_loop()
    give_up_at = loop.time() + SOCIAL_SEARCH_DEADLINE_SECONDS
    try:
        async with asyncio.timeout_at(give_up_at) as deadline, _social_slots.get():
            wait = _social_budget.reserve(within=give_up_at - loop.time())
            if wait is None:
                logger.warning("Analyst: social search refused by the budget")
                return _SocialMentions(
                    skipped=SOCIAL_SEARCH_DAY_SPENT if _social_budget.spent_today() else SOCIAL_SEARCH_BUSY
                )
            await asyncio.sleep(wait)
            collector = await asyncio.to_thread(reddit_service.get_reddit_collector)
            if collector.mock_mode or collector.reddit is None:  # it would make its mentions up, or has no client
                logger.warning("Analyst: the Reddit collector has no Reddit client, skipping sentiment")
                return _SocialMentions(skipped=SOCIAL_ANALYSIS_UNAVAILABLE)
            collected = await collector.collect(terms, limit=SOCIAL_MENTIONS_PER_TERM)
    except TimeoutError:
        if not deadline.expired():
            raise  # not the deadline's: a failure like any other
        logger.warning("Analyst: social search stopped at its deadline")
        return _SocialMentions(skipped=SOCIAL_SEARCH_BUSY)

    found: dict[tuple, CollectedMention] = {}
    for mention in collected:
        found.setdefault((mention.source, mention.source_id), mention)
    return _SocialMentions(mentions=list(found.values()))


async def _mention_score(text: str) -> float:
    """
    The sentiment of one mention's text, from -1 to 1, by the step's analyser
    (services/sentiment_analyzer.py: VADER, local, no AI call).
    """
    from services.sentiment_analyzer import sentiment_analyzer

    result = await sentiment_analyzer.analyze(text)
    return max(-1.0, min(1.0, float(result.score)))


def _published(mention: CollectedMention) -> float:
    """When `mention` was published, for sorting: the earliest of all when unknown."""
    published_at = mention.published_at
    return published_at.timestamp() if isinstance(published_at, datetime) else -math.inf


async def _analyse_mentions(mentions: list[CollectedMention], sentiment_data: SentimentData) -> list[float]:
    """
    The sentiment of the first MAX_SOCIAL_MENTIONS_ANALYSED mentions, each read up to
    MAX_MENTION_TEXT_ANALYSED characters, into `sentiment_data` (the counts, the average,
    and the first five quoted: made printable, cut to MAX_TOP_MENTION_LENGTH). Returns the
    scores from the oldest mention to the newest, for the trend: Reddit lists the newest
    first, and in that order a sentiment that improved read as a fall.
    """
    scored: list[tuple[float, float]] = []  # (published, score)
    for mention in mentions[:MAX_SOCIAL_MENTIONS_ANALYSED]:
        text = mention.content if isinstance(mention.content, str) else ""
        if not text.strip():
            continue
        try:
            score = await _mention_score(text[:MAX_MENTION_TEXT_ANALYSED])
        except ImportError:
            logger.warning("Analyst: SentimentAnalyzer not available")
            break
        except Exception as e:
            logger.warning("Analyst: a mention could not be analysed: %s", type(e).__name__)
            continue
        scored.append((_published(mention), score))
        if len(sentiment_data.top_mentions) < 5:
            snippet = _printable(text, MAX_TOP_MENTION_LENGTH)
            if snippet:
                sentiment_data.top_mentions.append(snippet)
        await asyncio.sleep(0)  # the analyser does not yield: let the other requests in between mentions

    scores = [score for _published_at, score in scored]
    if scores:
        sentiment_data.total_mentions = len(scores)
        sentiment_data.avg_score = sum(scores) / len(scores)
        sentiment_data.positive_count = sum(1 for s in scores if s > 0.1)
        sentiment_data.negative_count = sum(1 for s in scores if s < -0.1)
        sentiment_data.neutral_count = len(scores) - sentiment_data.positive_count - sentiment_data.negative_count
    return [score for _published_at, score in sorted(scored, key=lambda pair: pair[0])]


def _set_trend(scores: list[float], sentiment_data: SentimentData) -> None:
    """The trend of `scores` (oldest first) into `sentiment_data`: the newer half's average against the older half's."""
    mid = len(scores) // 2
    if mid == 0:
        return
    first_half = sum(scores[:mid]) / mid
    second_half = sum(scores[mid:]) / len(scores[mid:])
    diff = second_half - first_half
    if diff > 0.05:
        sentiment_data.trend = "rising"
        sentiment_data.trend_pct = round(diff * 100, 1)
    elif diff < -0.05:
        sentiment_data.trend = "falling"
        sentiment_data.trend_pct = round(abs(diff) * 100, 1)
    else:
        sentiment_data.trend = "stable"
        sentiment_data.trend_pct = 0.0


async def run_price_check(
    store_url: str,
    email: str,
    category: str | None = None,
) -> AsyncGenerator[dict]:
    """
    Run the full Price Check pipeline, yielding SSE events as each
    step completes.

    Usage:
        async for event in run_price_check(url, email):
            yield f"data: {json.dumps(event)}\\n\\n"
    """

    competitor_data = CompetitorData()
    sentiment_data = SentimentData()
    recommendation_data = RecommendationData()
    products: list[ScannedProduct] = []
    store_name = "Unknown Store"
    own_domain: str | None = None

    # ── SCOUT ─────────────────────────────────────────────────────

    yield _sse("scout", "started", "Scanning your storefront...")

    # Step 1: Scan the store
    try:
        scan_result = await scan_store(store_url)

        if scan_result.error:
            yield _sse("error", "error", scan_result.error)
            return

        products = scan_result.products
        store_name = scan_result.store_name
        own_domain = _own_domain(scan_result.store_url)

        yield _sse(
            "scout",
            "progress",
            f"Found {len(products)} products on {scan_result.platform.title()} store",
        )
    except Exception as e:
        logger.error("Scout: store scan failed: %s", type(e).__name__)
        yield _sse("error", "error", SCAN_FAILED)  # a fixed text: the exception's may come from the store
        return

    if not products:
        yield _sse("error", "error", "No products found. The store may be empty or password-protected.")
        return

    # Step 2: Find competitors
    yield _sse("scout", "progress", "Discovering competitors...")

    try:
        found = await _find_competitor_prices(_price_check_matcher(), products, own_domain)
        competitor_data.matches = found.points

        yield _sse("scout", "progress", found.message())

    except ImportError:
        logger.warning("Scout: CompetitorMatchingService not available, skipping")
        yield _sse("scout", "progress", "Competitor matching unavailable — skipping")
    except Exception as e:
        logger.warning("Scout: competitor discovery failed: %s", type(e).__name__)
        yield _sse("scout", "progress", "Competitor discovery encountered an issue — continuing")

    # Step 3: Scrape competitor prices (for matches without prices)
    yield _sse("scout", "progress", "Scraping competitor prices...")

    # DEAD CODE, and it must stay that way until it fetches through core.safe_fetch:
    # services/competitor_scraper.py defines no scrape_competitor_price (the import fails),
    # and no match is ever kept without a price (see above). Revived as it is, it would
    # fetch URLs supplied by a remote search provider (match.competitor_url) from this
    # public, unauthenticated stream: any such fetch must go through core.safe_fetch (the
    # address checked is the address contacted, every redirect checked, bounded body and
    # deadline), and nothing it reads or raises may reach the stream unchecked.
    try:
        from services.competitor_scraper import scrape_competitor_price

        for match in competitor_data.matches:
            if match.competitor_price <= 0 and match.competitor_url:
                try:
                    price = await scrape_competitor_price(match.competitor_url)
                    if price and price > 0:
                        match.competitor_price = price
                        match.gap_percent = round(((match.your_price - price) / price) * 100, 1)
                except Exception:
                    continue

    except ImportError:
        logger.warning("Scout: competitor_scraper not available")
    except Exception as e:
        logger.warning("Scout: price scraping failed: %s", type(e).__name__)

    competitor_data.matches = [m for m in competitor_data.matches if m.competitor_price > 0]

    unique_competitors = len(set(m.competitor_name for m in competitor_data.matches))
    yield _sse(
        "scout",
        "done",
        f"Scanned {len(products)} products · {unique_competitors} competitors found · {len(competitor_data.matches)} price comparisons",
    )

    # ── ANALYST ───────────────────────────────────────────────────

    yield _sse("analyst", "started", "Searching social mentions...")

    try:
        social = await _find_social_mentions(store_name, products)
        if social.skipped:
            yield _sse("analyst", "progress", social.skipped)
        else:
            logger.info("Analyst: %d social mentions found", len(social.mentions))
            yield _sse("analyst", "progress", f"Found {len(social.mentions)} social mentions")
            yield _sse("analyst", "progress", "Analyzing sentiment signals...")
            scores = await _analyse_mentions(social.mentions, sentiment_data)
            yield _sse("analyst", "progress", "Detecting sentiment trends...")
            _set_trend(scores, sentiment_data)

    except ImportError as e:  # the collector, or PRAW
        logger.warning("Analyst: the Reddit collector is not available, skipping sentiment: %s", type(e).__name__)
        yield _sse("analyst", "progress", SOCIAL_ANALYSIS_UNAVAILABLE)
    except Exception as e:
        logger.warning("Analyst: social scan failed: %s", type(e).__name__)
        yield _sse("analyst", "progress", SOCIAL_SCAN_ISSUE)

    pos_pct = round((sentiment_data.positive_count / max(sentiment_data.total_mentions, 1)) * 100)
    yield _sse(
        "analyst",
        "done",
        f"{sentiment_data.total_mentions} mentions · {pos_pct}% positive · trend {sentiment_data.trend}",
    )

    # ── STRATEGIST ────────────────────────────────────────────────

    yield _sse("strategist", "started", "Processing pricing signals...")

    try:
        yield _sse("strategist", "progress", "Calculating optimal prices...")

        opportunities: list[PriceCheckOpportunity] = []

        for match in competitor_data.matches:
            gap = match.gap_percent

            if abs(gap) < 5:
                continue

            if gap > 0:
                suggested = round(match.your_price * (1 - min(gap, 30) / 200), 2)
                reason = f"Priced {abs(gap):.0f}% above {match.competitor_name}. Consider competitive positioning."
                confidence = min(80, 50 + abs(gap) * 0.5)
            else:
                sentiment_boost = max(0, sentiment_data.avg_score * 10)
                suggested = round(match.your_price * (1 + min(abs(gap), 20) / 200), 2)
                reason = (
                    f"Priced {abs(gap):.0f}% below market. Positive sentiment suggests room to increase."
                    if sentiment_data.avg_score > 0
                    else f"Priced {abs(gap):.0f}% below market. Review competitive position."
                )
                confidence = min(75, 40 + abs(gap) * 0.3 + sentiment_boost)

            if not any(o.product_name == match.product_name for o in opportunities):
                opportunities.append(
                    PriceCheckOpportunity(
                        product_name=match.product_name,
                        current_price=match.your_price,
                        suggested_price=suggested,
                        reason=reason,
                        confidence=round(confidence, 1),
                    )
                )

        opportunities.sort(
            key=lambda o: abs(o.suggested_price - o.current_price),
            reverse=True,
        )

        recommendation_data.opportunities = opportunities[:10]

        yield _sse("strategist", "progress", "Estimating revenue impact...")

        if opportunities:
            avg_conf = sum(o.confidence for o in opportunities) / len(opportunities)
            if competitor_data.matches and sentiment_data.total_mentions > 0:
                avg_conf = min(95, avg_conf + 10)
            recommendation_data.overall_confidence = round(avg_conf, 1)
        else:
            recommendation_data.overall_confidence = 30.0

    except Exception as e:
        logger.warning("Strategist: recommendation generation failed: %s", type(e).__name__)
        yield _sse("strategist", "progress", "Recommendation engine encountered an issue — continuing")

    try:
        from services.pricing_engine import PricingEngine  # noqa: F401

        logger.info("Strategist: PricingEngine available for enhanced analysis")
    except ImportError:
        logger.info("Strategist: PricingEngine not available, using built-in logic")
    except Exception:
        pass

    yield _sse("strategist", "progress", "Building your report...")

    total_opps = len(recommendation_data.opportunities)
    yield _sse(
        "strategist",
        "done",
        f"{total_opps} repricing opportunities · {recommendation_data.overall_confidence:.0f}% confidence",
    )

    # ── ASSEMBLE REPORT ───────────────────────────────────────────

    report = generate_report(
        store_name=store_name,
        store_url=store_url,
        email=email,
        products=products,
        competitor_data=competitor_data,
        sentiment_data=sentiment_data,
        recommendation_data=recommendation_data,
    )

    yield _sse("complete", "done", "Report ready", data=report.model_dump())
