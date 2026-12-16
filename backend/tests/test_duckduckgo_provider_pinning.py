"""
Where the DuckDuckGo search provider's request goes, and when none is sent
(services/competitor_matching/providers/duckduckgo.py).

It used to follow redirects on a plain httpx client, so an answer naming an internal
address in its Location had that address fetched. Now the request is sent on
core.safe_fetch.PinnedTransport, to DuckDuckGo's own two hosts only, at an address the
transport's one lookup checked as public, and no redirect is followed.

Throttling (2026-12-10): requests made at the same moment are spaced by the provider's
delay too (they all used to be sent at once); a refusal (403, 429, or the challenge page,
as a 202 or a 200) is a failed search, rate limited, never an empty list of results; and
after one, nothing is sent for BLOCK_COOLDOWN_SECONDS.

Nothing leaves the process: names resolve from a table (core.url_validation's
socket.getaddrinfo), and what the pinned transport would send to the checked address
reaches an httpx.MockTransport instead (core.safe_fetch._wire_transport, the seam
core/safe_fetch.py documents). Every lookup and every request is recorded.
"""

import asyncio
import itertools
import socket
import time
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
import pytest

from services.competitor_matching.providers.duckduckgo import DuckDuckGoProvider
from services.competitor_matching.schemas import MatchSearchRequest

PUBLIC = "93.184.216.34"
HOST = "html.duckduckgo.com"
LITE_HOST = "lite.duckduckgo.com"
RESULTS = """
<div class="result">
    <a class="result__a" href="https://www.amazon.com/widget">Widget Pro</a>
    <div class="result__snippet">Only $49.99 - Great product</div>
</div>
"""
# The page DuckDuckGo answers a client it throttles with (as a 202, or a 200): no results markup.
CHALLENGE = """
<html><body>
<div class="anomaly-modal__mask"><div class="anomaly-modal__modal" data-testid="anomaly-modal">
  <div class="anomaly-modal__title">Unfortunately, bots use DuckDuckGo too.</div>
  <form id="challenge-form" action="//duckduckgo.com/anomaly.js?sv=html" method="POST">
    <input type="hidden" name="challenge" value="0123">
  </form>
</div></div>
</body></html>
"""
BLOCKED = "Blocked by DuckDuckGo (challenge page)"


class Network:
    """DuckDuckGo's hosts resolve to a public address; no other name resolves. Every request gets `answer`."""

    def __init__(self):
        self.names: dict[str, list[str]] = {HOST: [PUBLIC], LITE_HOST: [PUBLIC]}
        self.lookups: list[str] = []
        self.requests: list[httpx.Request] = []
        self.answer = lambda request: httpx.Response(200, text=RESULTS, headers={"Content-Type": "text/html"})

    def getaddrinfo(self, host, *args, **kwargs):
        self.lookups.append(host)
        addresses = self.names.get(host)
        if addresses is None:
            raise socket.gaierror(socket.EAI_NONAME, "no such host in this test")
        return [
            (socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))
            for address in addresses
        ]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.answer(request)

    @property
    def sent(self) -> list[tuple[str, str, str, str | None]]:
        """(method, address connected to, Host header, TLS server name) of every request."""
        return [
            (request.method, request.url.host, request.headers["host"], request.extensions.get("sni_hostname"))
            for request in self.requests
        ]


@pytest.fixture
def network():
    net = Network()
    with (
        patch("core.safe_fetch._wire_transport", side_effect=lambda verify: httpx.MockTransport(net.handle)),
        patch("core.url_validation.socket.getaddrinfo", side_effect=net.getaddrinfo),
    ):
        yield net


async def search(use_lite: bool = False):
    provider = DuckDuckGoProvider(use_lite=use_lite, delay_between_requests=0)
    return await provider.search(MatchSearchRequest(product_name="Widget Pro", max_results=5))


class TestRedirectsAreNotFollowed:
    @pytest.mark.parametrize(
        "location",
        [
            "http://127.0.0.1:8080/admin",
            "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
            "http://10.0.0.5/internal",
            "http://[::1]:6379/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "https://html.duckduckgo.com/html/?q=widget",  # not even to DuckDuckGo itself
        ],
    )
    async def test_a_redirect_to_another_address_is_not_followed(self, network, location):
        network.answer = lambda request: httpx.Response(302, headers={"Location": location})

        result = await search()

        assert (result.success, result.products, result.error) == (False, [], "HTTP 302: redirect not followed")
        assert network.sent == [("POST", PUBLIC, HOST, HOST)]  # DuckDuckGo's checked address, once
        assert network.lookups == [HOST]  # the Location's host was never looked up

    @pytest.mark.parametrize("status_code", [301, 303, 307, 308])
    async def test_no_redirect_status_is_followed(self, network, status_code):
        network.answer = lambda request: httpx.Response(status_code, headers={"Location": "http://127.0.0.1/"})

        result = await search()

        assert (result.success, result.error) == (False, f"HTTP {status_code}: redirect not followed")
        assert network.sent == [("POST", PUBLIC, HOST, HOST)]


class TestTheSearchIsPinned:
    @pytest.mark.parametrize(("use_lite", "host", "path"), [(False, HOST, "/html/"), (True, LITE_HOST, "/lite/")])
    async def test_the_search_goes_to_the_address_its_lookup_checked_and_is_read(self, network, use_lite, host, path):
        result = await search(use_lite)

        assert result.success is True
        assert [(product.url, product.price) for product in result.products] == [
            ("https://www.amazon.com/widget", Decimal("49.99"))
        ]
        assert network.lookups == [host]
        assert network.sent == [("POST", PUBLIC, host, host)]
        [request] = network.requests
        assert request.url.path == path
        assert parse_qs(request.content.decode("ascii")) == {"q": ["Widget Pro buy price shop"], "kl": ["us-en"]}

    @pytest.mark.parametrize(
        "addresses",
        [["127.0.0.1"], ["10.0.0.5"], ["::1"], [PUBLIC, "169.254.169.254"]],
        ids=["loopback", "private", "ipv6-loopback", "one-of-several"],
    )
    async def test_a_duckduckgo_host_with_an_address_that_is_not_public_is_sent_nothing(self, network, addresses):
        network.names[HOST] = addresses

        result = await search()

        assert (result.success, result.error) == (False, "Request refused: the host is not a public internet address")
        assert network.requests == []

    async def test_a_duckduckgo_host_without_an_address_is_sent_nothing(self, network):
        del network.names[HOST]

        result = await search()

        assert (result.success, result.error) == (False, "Request refused: the host name could not be resolved")
        assert network.requests == []

    async def test_a_host_other_than_duckduckgos_is_sent_nothing(self, network, monkeypatch):
        """The allow-list (HOSTS) itself: a public host that resolves is refused before it is looked up."""
        monkeypatch.setattr(DuckDuckGoProvider, "ENDPOINT", "https://other.example/html/")
        network.names["other.example"] = [PUBLIC]

        result = await search()

        assert (result.success, result.error) == (
            False,
            "Request refused: the host is not one these requests may go to",
        )
        assert network.lookups == []
        assert network.requests == []


def answer_with(status_code: int, text: str = ""):
    return lambda request: httpx.Response(status_code, text=text, headers={"Content-Type": "text/html"})


class TestARefusalIsAFailedSearch:
    @pytest.mark.parametrize("status_code", [202, 200])
    async def test_the_challenge_page_is_a_failed_search_not_an_empty_one(self, network, status_code):
        """Parsed as a page without results, it was a success with no products, and cached for 24 h."""
        network.answer = answer_with(status_code, CHALLENGE)

        result = await search()

        assert (result.success, result.rate_limited, result.products, result.error) == (False, True, [], BLOCKED)

    async def test_a_202_is_a_refusal_whatever_its_page(self, network):
        network.answer = answer_with(202, RESULTS)

        result = await search()

        assert (result.success, result.rate_limited, result.error) == (False, True, BLOCKED)

    @pytest.mark.parametrize(
        ("status_code", "error"),
        [(403, "Blocked by DuckDuckGo (try again later)"), (429, "Rate limited by DuckDuckGo (try again later)")],
    )
    async def test_a_403_or_429_is_a_refusal(self, network, status_code, error):
        network.answer = answer_with(status_code)

        result = await search()

        assert (result.success, result.rate_limited, result.error) == (False, True, error)

    async def test_a_result_that_only_mentions_the_challenge_markup_is_still_a_result(self, network):
        """What a result says is escaped in the page: only DuckDuckGo's own markup is a challenge."""
        network.answer = answer_with(
            200,
            RESULTS.replace(
                "Great product", "&lt;div class=&quot;anomaly-modal&quot; id=&quot;challenge-form&quot;&gt;"
            ),
        )

        result = await search()

        assert result.success is True
        assert [product.price for product in result.products] == [Decimal("49.99")]

    async def test_a_page_without_results_is_an_empty_success(self, network):
        network.answer = answer_with(200, "<html><body><div class='no-results'>No results.</div></body></html>")

        result = await search()

        assert (result.success, result.products) == (True, [])


@pytest.fixture
def send_times(network):
    """time.monotonic() of every request as the stand-in network receives it (the answer is RESULTS)."""
    times: list[float] = []

    def answer(request):
        times.append(time.monotonic())
        return httpx.Response(200, text=RESULTS, headers={"Content-Type": "text/html"})

    network.answer = answer
    return times


def request_for(i: int = 0) -> MatchSearchRequest:
    return MatchSearchRequest(product_name=f"Widget Pro {i}", max_results=5)


class TestThrottling:
    async def test_searches_made_at_the_same_moment_are_spaced_by_the_delay(self, network, send_times):
        """They all read the same last-request time, slept the same wait and were sent together (gaps of ~0)."""
        provider = DuckDuckGoProvider(delay_between_requests=0.4)

        results = await asyncio.gather(*(provider.search(request_for(i)) for i in range(4)))

        assert all(result.success for result in results)
        assert len(send_times) == 4
        gaps = [later - earlier for earlier, later in itertools.pairwise(send_times)]
        # The turns are 0.4 s apart; what happens between a turn and the request reaching
        # the network varies from one request to the next, by far less than 0.2 s.
        assert min(gaps) >= 0.2, gaps

    @pytest.mark.parametrize(
        "refusal",
        [answer_with(403), answer_with(429), answer_with(202, CHALLENGE), answer_with(200, CHALLENGE)],
        ids=["403", "429", "202", "200-challenge"],
    )
    async def test_after_a_refusal_nothing_is_sent_during_the_cooldown(self, network, refusal):
        network.answer = refusal
        provider = DuckDuckGoProvider(delay_between_requests=0)

        first = await provider.search(request_for(1))
        later = [await provider.search(request_for(i)) for i in range(2, 5)]

        assert (first.success, first.rate_limited) == (False, True)
        assert [result.success for result in later] == [False] * 3
        assert len(network.requests) == 1
        assert provider.is_available() is False  # so the matching service does not pick it meanwhile

    async def test_once_the_cooldown_has_passed_a_search_is_sent_again(self, network, monkeypatch):
        monkeypatch.setattr(DuckDuckGoProvider, "BLOCK_COOLDOWN_SECONDS", 0.2)
        network.answer = answer_with(403)
        provider = DuckDuckGoProvider(delay_between_requests=0)

        refused = await provider.search(request_for(1))
        network.answer = answer_with(200, RESULTS)
        await asyncio.sleep(0.25)
        again = await provider.search(request_for(2))

        assert (refused.success, again.success) == (False, True)
        assert len(network.requests) == 2
        assert provider.is_available() is True

    async def test_a_search_waiting_for_its_turn_when_a_refusal_comes_is_not_sent(self, network):
        network.answer = answer_with(403)
        provider = DuckDuckGoProvider(delay_between_requests=1.0)  # the 403 comes well before the second turn

        first, waiting = await asyncio.gather(provider.search(request_for(1)), provider.search(request_for(2)))

        assert len(network.requests) == 1
        assert (first.success, first.rate_limited) == (False, True)
        assert (waiting.success, waiting.rate_limited, waiting.error) == (
            False,
            True,
            "DuckDuckGo is refusing searches: none is sent until its cooldown ends",
        )

    async def test_a_failure_that_is_no_refusal_stops_nothing(self, network):
        network.answer = answer_with(503)
        provider = DuckDuckGoProvider(delay_between_requests=0)

        results = [await provider.search(request_for(i)) for i in range(2)]

        assert [(result.success, result.rate_limited) for result in results] == [(False, False)] * 2
        assert len(network.requests) == 2
        assert provider.is_available() is True
