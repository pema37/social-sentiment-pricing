"""
Tests for services/notification/webhook_service.py

WebhookService — WebhookResult dataclass, send_alert with retries,
HMAC-SHA256 signing, payload/header builders, URL masking.

send_alert goes through core.safe_fetch (2026-12-01), and its tests drive that real
fetch: host names resolve from a table (any other name does not resolve, so no real
resolver is asked: the names the tests always used, test.com among them, are in it), and
requests reach a stand-in for the wire instead of a network. Where the tests read what
httpx's client.post was called with, they read what safe_fetch.fetch was called with
(`fetches`, a spy that calls the real fetch) and what arrived on the wire.

Also pinned: an ordinary merchant webhook is delivered as before; internal addresses are
never contacted, on the first request or behind a redirect (a POST is not redirected, and a
redirect whose Location httpx cannot complete is refused once); a name whose second answer
is internal is contacted only at the address checked; an unresolvable name is refused; the
answer is bounded and never reported; fixed errors.
"""

import asyncio
import hashlib
import hmac
import json
import socket
import threading
import time
from dataclasses import fields
from unittest.mock import AsyncMock, patch

import httpx
import pytest

import core.safe_fetch as safe_fetch
import services.notification.webhook_service as webhook_service
from services.notification.webhook_service import WebhookResult, WebhookService

SVC_MOD = "services.notification.webhook_service"
PUBLIC = "93.184.216.34"


# ──────────────────────────────────────────────
# The network: names from a table, requests to a stand-in wire
# ──────────────────────────────────────────────
class Resolver:
    """getaddrinfo() from a table; an entry lists one answer per lookup, the last repeating."""

    def __init__(self):
        self.table: dict[str, list] = {}
        self.lookups: list[str] = []
        self.threads: list[str] = []

    def answers(self, name: str, *answers) -> None:
        self.table[name] = list(answers)

    def getaddrinfo(self, host, *args, **kwargs):
        self.lookups.append(host)
        self.threads.append(threading.current_thread().name)
        answers = self.table.get(host)
        if answers is None:
            raise socket.gaierror(socket.EAI_NONAME, "no such host in the test's table")
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 0, 0, 0))
            if ":" in address
            else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))
            for address in answer
        ]


@pytest.fixture(autouse=True)
def dns():
    resolver = Resolver()
    for name in ("test.com", "hooks.merchant.example"):
        resolver.answers(name, [PUBLIC])
    with patch("core.url_validation.socket.getaddrinfo", side_effect=resolver.getaddrinfo):
        yield resolver


class Network:
    """The wire under core.safe_fetch: answers with `handler`; a request while none is set fails the test."""

    def __init__(self):
        self.handler = None
        self.requests: list[httpx.Request] = []
        self.bodies: list[bytes] = []
        self.unexpected: list[str] = []

    def wire(self, verify):
        return httpx.MockTransport(self._handle)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.bodies.append(await request.aread())
        if self.handler is None:
            self.unexpected.append(f"{request.method} {request.headers.get('host')}")
            raise AssertionError("a request this test prepared no answer for")
        answer = self.handler(request)
        if asyncio.iscoroutine(answer):
            answer = await answer
        return answer

    @property
    def urls(self) -> list[str]:
        return [f"{r.url.scheme}://{r.headers['host']}{r.url.raw_path.decode('ascii')}" for r in self.requests]

    @property
    def addresses(self) -> list[str]:
        return [r.url.host for r in self.requests]


@pytest.fixture(autouse=True)
def net():
    network = Network()
    with patch("core.safe_fetch._wire_transport", side_effect=network.wire):
        yield network
    assert network.unexpected == [], f"requests nothing was prepared for: {network.unexpected}"


@pytest.fixture
def fetches():
    """Every call of core.safe_fetch.fetch, with its arguments; each goes through to the real fetch."""
    with patch.object(safe_fetch, "fetch", wraps=safe_fetch.fetch) as spy:
        yield spy


def answer(status_code: int, text: str = "") -> httpx.Response:
    return httpx.Response(status_code, text=text)


def in_turn(*answers):
    remaining = list(answers)

    def next_answer(request):
        item = remaining.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    return next_answer


def raising(exception: BaseException):
    def handler(request):
        raise exception

    return handler


# ──────────────────────────────────────────────
# WebhookResult dataclass
# ──────────────────────────────────────────────
class TestWebhookResult:
    def test_success(self):
        r = WebhookResult(success=True, status_code=200)
        assert r.success is True
        assert r.status_code == 200
        assert r.error is None

    def test_failure(self):
        r = WebhookResult(success=False, error="timeout")
        assert r.success is False
        assert r.error == "timeout"

    def test_defaults(self):
        r = WebhookResult(success=True)
        assert r.status_code is None
        assert r.error is None

    def test_field_count(self):
        assert len(fields(WebhookResult)) == 3

    def test_all_fields(self):
        r = WebhookResult(success=False, status_code=500, error="Server error")
        assert r.success is False
        assert r.status_code == 500
        assert r.error == "Server error"


# ──────────────────────────────────────────────
# WebhookService — init
# ──────────────────────────────────────────────
class TestWebhookServiceInit:
    def test_timeout_default(self):
        svc = WebhookService()
        assert svc.timeout == 10.0

    def test_max_retries_default(self):
        svc = WebhookService()
        assert svc.max_retries == 2


# ──────────────────────────────────────────────
# WebhookService — _build_payload
# ──────────────────────────────────────────────
class TestBuildPayload:
    def test_returns_dict(self):
        svc = WebhookService()
        result = svc._build_payload(
            alert_id="a-1",
            alert_title="T",
            alert_message="M",
            alert_type="sentiment_drop",
            severity="high",
            alert_data=None,
        )
        assert isinstance(result, dict)

    def test_event_field(self):
        svc = WebhookService()
        result = svc._build_payload(
            alert_id=None,
            alert_title="T",
            alert_message="M",
            alert_type=None,
            severity="medium",
            alert_data=None,
        )
        assert result["event"] == "alert"

    def test_source_field(self):
        svc = WebhookService()
        result = svc._build_payload(
            alert_id=None,
            alert_title="T",
            alert_message="M",
            alert_type=None,
            severity="medium",
            alert_data=None,
        )
        assert result["source"] == "social-sentiment-pricing"

    def test_timestamp_is_int(self):
        svc = WebhookService()
        result = svc._build_payload(
            alert_id=None,
            alert_title="T",
            alert_message="M",
            alert_type=None,
            severity="medium",
            alert_data=None,
        )
        assert isinstance(result["timestamp"], int)

    def test_alert_fields(self):
        svc = WebhookService()
        result = svc._build_payload(
            alert_id="a-1",
            alert_title="My Alert",
            alert_message="Something happened",
            alert_type="price_change",
            severity="critical",
            alert_data=None,
        )
        alert = result["alert"]
        assert alert["id"] == "a-1"
        assert alert["title"] == "My Alert"
        assert alert["message"] == "Something happened"
        assert alert["type"] == "price_change"
        assert alert["severity"] == "critical"

    def test_none_alert_id(self):
        svc = WebhookService()
        result = svc._build_payload(
            alert_id=None,
            alert_title="T",
            alert_message="M",
            alert_type=None,
            severity="medium",
            alert_data=None,
        )
        assert result["alert"]["id"] is None

    def test_with_alert_data(self):
        svc = WebhookService()
        data = {"product_id": "123", "score": -0.45}
        result = svc._build_payload(
            alert_id=None,
            alert_title="T",
            alert_message="M",
            alert_type=None,
            severity="medium",
            alert_data=data,
        )
        assert result["alert"]["data"] == data

    def test_without_alert_data(self):
        svc = WebhookService()
        result = svc._build_payload(
            alert_id=None,
            alert_title="T",
            alert_message="M",
            alert_type=None,
            severity="medium",
            alert_data=None,
        )
        assert "data" not in result["alert"]

    def test_empty_alert_data(self):
        svc = WebhookService()
        result = svc._build_payload(
            alert_id=None,
            alert_title="T",
            alert_message="M",
            alert_type=None,
            severity="medium",
            alert_data={},
        )
        # Empty dict is falsy, so data should not be added
        assert "data" not in result["alert"]


# ──────────────────────────────────────────────
# WebhookService — _build_headers
# ──────────────────────────────────────────────
class TestBuildHeaders:
    # _build_headers takes the already-serialized request body (bytes) so the
    # signature covers exactly what goes on the wire (BUG-171).

    def test_content_type(self):
        svc = WebhookService()
        headers = svc._build_headers(b'{"key": "val"}', None)
        assert headers["Content-Type"] == "application/json"

    def test_user_agent(self):
        svc = WebhookService()
        headers = svc._build_headers(b'{"key": "val"}', None)
        assert headers["User-Agent"] == "SSP-Webhook/1.0"

    def test_no_signature_without_secret(self):
        svc = WebhookService()
        headers = svc._build_headers(b'{"key": "val"}', None)
        assert "X-SSP-Signature" not in headers
        assert "X-SSP-Timestamp" not in headers

    def test_signature_with_secret(self):
        svc = WebhookService()
        payload_bytes = b'{"key": "val"}'
        headers = svc._build_headers(payload_bytes, "my-secret")
        assert "X-SSP-Signature" in headers
        assert headers["X-SSP-Signature"].startswith("sha256=")

    def test_timestamp_with_secret(self):
        svc = WebhookService()
        headers = svc._build_headers(b'{"k": "v"}', "secret")
        assert "X-SSP-Timestamp" in headers
        ts = int(headers["X-SSP-Timestamp"])
        assert abs(ts - int(time.time())) <= 2

    def test_signature_is_valid_hmac(self):
        svc = WebhookService()
        # Deliberately not canonical JSON (unsorted keys, compact separators): the
        # signature must cover these exact bytes, not a re-serialized form of them.
        payload_bytes = b'{"num":42,"hello":"world"}'
        secret = "test-secret"
        headers = svc._build_headers(payload_bytes, secret)

        # Reproduce the HMAC
        expected = hmac.new(
            secret.encode("utf-8"),
            payload_bytes,
            hashlib.sha256,
        ).hexdigest()

        actual = headers["X-SSP-Signature"].replace("sha256=", "")
        assert actual == expected

    def test_empty_secret_no_signature(self):
        svc = WebhookService()
        headers = svc._build_headers(b'{"k": "v"}', "")
        # Empty string is falsy
        assert "X-SSP-Signature" not in headers

    def test_always_has_base_headers(self):
        svc = WebhookService()
        headers = svc._build_headers(b"{}", "secret")
        assert "Content-Type" in headers
        assert "User-Agent" in headers


# ──────────────────────────────────────────────
# WebhookService — _mask_url
# ──────────────────────────────────────────────
class TestMaskUrl:
    def test_short_url_unchanged(self):
        svc = WebhookService()
        assert svc._mask_url("https://short.com") == "https://short.com"

    def test_long_url_masked(self):
        svc = WebhookService()
        url = "https://myserver.com/very/long/webhook/path/secret123"
        masked = svc._mask_url(url)
        assert "..." in masked
        assert len(masked) < len(url)

    def test_exactly_30_chars_not_masked(self):
        svc = WebhookService()
        url = "a" * 30
        assert svc._mask_url(url) == url

    def test_31_chars_masked(self):
        svc = WebhookService()
        url = "a" * 31
        masked = svc._mask_url(url)
        assert "..." in masked

    def test_mask_preserves_start_and_end(self):
        svc = WebhookService()
        url = "https://example.com/webhooks/secret-token-12345"
        masked = svc._mask_url(url)
        # url[:20] + "..." + url[-10:]
        assert masked.startswith(url[:20])
        assert masked.endswith(url[-10:])


# ──────────────────────────────────────────────
# WebhookService — _sleep
# ──────────────────────────────────────────────
class TestSleep:
    @pytest.mark.asyncio
    async def test_calls_asyncio_sleep(self):
        svc = WebhookService()
        with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            await svc._sleep(5.0)
            mock_sleep.assert_called_once_with(5.0)


# ──────────────────────────────────────────────
# WebhookService — send_alert
#
# Inputs changed (2026-12-01): these tests replaced httpx.AsyncClient; send_alert now
# sends through core.safe_fetch, so they answer on the stand-in wire instead (the same
# statuses and exceptions), and read the call from `fetches` (the arguments of the real
# fetch: positional URL, content=, headers=) where they read mock_client.post. test.com
# resolves from the table. The assertions are unchanged.
# ──────────────────────────────────────────────
class TestSendAlert:
    @pytest.mark.asyncio
    async def test_no_url_returns_failure(self):
        svc = WebhookService()
        result = await svc.send_alert(
            webhook_url="",
            alert_title="T",
            alert_message="M",
        )
        assert result.success is False
        assert "No webhook URL" in result.error

    @pytest.mark.asyncio
    async def test_none_url_returns_failure(self):
        svc = WebhookService()
        result = await svc.send_alert(
            webhook_url=None,
            alert_title="T",
            alert_message="M",
        )
        assert result.success is False

    @pytest.mark.asyncio
    async def test_success_200(self, net):
        svc = WebhookService()
        net.handler = lambda request: answer(200)

        result = await svc.send_alert(
            webhook_url="https://test.com/hook",
            alert_title="T",
            alert_message="M",
        )

        assert result.success is True
        assert result.status_code == 200

    @pytest.mark.asyncio
    async def test_success_202(self, net):
        svc = WebhookService()
        net.handler = lambda request: answer(202)

        result = await svc.send_alert(
            webhook_url="https://test.com",
            alert_title="T",
            alert_message="M",
        )

        assert result.success is True
        assert result.status_code == 202

    @pytest.mark.asyncio
    async def test_success_204(self, net):
        svc = WebhookService()
        net.handler = lambda request: answer(204)

        result = await svc.send_alert(
            webhook_url="https://test.com",
            alert_title="T",
            alert_message="M",
        )

        assert result.success is True

    @pytest.mark.asyncio
    async def test_non_success_status_retries_and_fails(self, net):
        svc = WebhookService()
        svc.max_retries = 1
        net.handler = lambda request: answer(500, "Internal Server Error")

        with patch.object(svc, "_sleep", new_callable=AsyncMock):
            result = await svc.send_alert(
                webhook_url="https://test.com",
                alert_title="T",
                alert_message="M",
            )

        assert result.success is False
        assert "500" in result.error
        assert "Internal Server Error" not in result.error  # the answer is never reported
        assert len(net.requests) == 2

    @pytest.mark.asyncio
    async def test_timeout_retries_and_fails(self, net):
        svc = WebhookService()
        svc.max_retries = 1
        net.handler = raising(httpx.TimeoutException("timeout"))

        with patch.object(svc, "_sleep", new_callable=AsyncMock):
            result = await svc.send_alert(
                webhook_url="https://test.com",
                alert_title="T",
                alert_message="M",
            )

        assert result.success is False
        assert "timed out" in result.error
        assert len(net.requests) == 2

    @pytest.mark.asyncio
    async def test_connect_error_retries(self, net):
        svc = WebhookService()
        svc.max_retries = 1
        net.handler = raising(httpx.ConnectError("refused"))

        with patch.object(svc, "_sleep", new_callable=AsyncMock):
            result = await svc.send_alert(
                webhook_url="https://test.com",
                alert_title="T",
                alert_message="M",
            )

        assert result.success is False
        assert "Connection failed" in result.error
        assert "refused" not in result.error  # nor the exception's text
        assert len(net.requests) == 2

    @pytest.mark.asyncio
    async def test_generic_exception_retries(self, net):
        svc = WebhookService()
        svc.max_retries = 0
        net.handler = raising(Exception("unexpected"))

        result = await svc.send_alert(
            webhook_url="https://test.com",
            alert_title="T",
            alert_message="M",
        )

        assert result.success is False
        assert "unexpected" in result.error

    @pytest.mark.asyncio
    async def test_retries_correct_count(self, net):
        svc = WebhookService()
        svc.max_retries = 2
        net.handler = lambda request: answer(500, "error")

        with patch.object(svc, "_sleep", new_callable=AsyncMock) as mock_sleep:
            await svc.send_alert(
                webhook_url="https://test.com",
                alert_title="T",
                alert_message="M",
            )

        # 3 attempts total (initial + 2 retries), 2 sleeps
        assert mock_sleep.call_count == 2
        assert len(net.requests) == 3

    @pytest.mark.asyncio
    async def test_exponential_backoff_delays(self, net):
        svc = WebhookService()
        svc.max_retries = 2
        net.handler = lambda request: answer(500, "error")

        with patch.object(svc, "_sleep", new_callable=AsyncMock) as mock_sleep:
            await svc.send_alert(
                webhook_url="https://test.com",
                alert_title="T",
                alert_message="M",
            )

        delays = [c[0][0] for c in mock_sleep.call_args_list]
        assert delays == [1, 2]  # 2^0=1, 2^1=2

    @pytest.mark.asyncio
    async def test_success_on_retry(self, net):
        svc = WebhookService()
        svc.max_retries = 2
        net.handler = in_turn(answer(500, "error"), answer(200))

        with patch.object(svc, "_sleep", new_callable=AsyncMock):
            result = await svc.send_alert(
                webhook_url="https://test.com",
                alert_title="T",
                alert_message="M",
            )

        assert result.success is True
        assert result.status_code == 200

    @pytest.mark.asyncio
    async def test_sends_json_payload(self, net, fetches):
        svc = WebhookService()
        net.handler = lambda request: answer(200)

        await svc.send_alert(
            webhook_url="https://test.com",
            alert_title="T",
            alert_message="M",
        )

        call_kwargs = fetches.call_args[1]
        # The body is serialized once and sent as raw bytes (content=), never
        # json=, so nothing can re-serialize what was signed (BUG-171).
        assert "json" not in call_kwargs
        body = call_kwargs["content"]
        assert isinstance(body, bytes)
        assert json.loads(body)["event"] == "alert"
        assert call_kwargs["headers"]["Content-Type"] == "application/json"
        assert net.bodies == [body]  # exactly those bytes arrived
        assert net.requests[0].headers["content-type"] == "application/json"

    @pytest.mark.asyncio
    async def test_signature_matches_transmitted_body(self, net, fetches):
        svc = WebhookService()
        secret = "my-secret"
        net.handler = lambda request: answer(200)

        await svc.send_alert(
            webhook_url="https://test.com",
            alert_title="T",
            alert_message="M",
            webhook_secret=secret,
            alert_data={"zeta": 1, "alpha": 2},
        )

        call_kwargs = fetches.call_args[1]

        # BUG-171: verify the way a receiver does - HMAC over the raw body received
        expected = hmac.new(
            secret.encode("utf-8"),
            call_kwargs["content"],
            hashlib.sha256,
        ).hexdigest()
        assert call_kwargs["headers"]["X-SSP-Signature"] == f"sha256={expected}"
        received = hmac.new(secret.encode("utf-8"), net.bodies[0], hashlib.sha256).hexdigest()
        assert net.requests[0].headers["x-ssp-signature"] == f"sha256={received}"

    @pytest.mark.asyncio
    async def test_sends_headers(self, net, fetches):
        svc = WebhookService()
        net.handler = lambda request: answer(200)

        await svc.send_alert(
            webhook_url="https://test.com",
            alert_title="T",
            alert_message="M",
            webhook_secret="my-secret",
        )

        call_kwargs = fetches.call_args[1]
        headers = call_kwargs["headers"]
        assert "X-SSP-Signature" in headers
        assert "x-ssp-signature" in net.requests[0].headers
        assert "x-ssp-timestamp" in net.requests[0].headers

    @pytest.mark.asyncio
    async def test_zero_retries(self, net, fetches):
        svc = WebhookService()
        svc.max_retries = 0
        net.handler = lambda request: answer(500, "fail")

        result = await svc.send_alert(
            webhook_url="https://test.com",
            alert_title="T",
            alert_message="M",
        )

        assert result.success is False
        # Only 1 attempt with 0 retries
        assert fetches.call_count == 1
        assert len(net.requests) == 1

    @pytest.mark.asyncio
    async def test_default_severity(self, net, fetches):
        svc = WebhookService()
        net.handler = lambda request: answer(200)

        await svc.send_alert(
            webhook_url="https://test.com",
            alert_title="T",
            alert_message="M",
        )

        payload = json.loads(fetches.call_args[1]["content"])
        assert payload["alert"]["severity"] == "medium"


# ──────────────────────────────────────────────
# WebhookService — through core.safe_fetch
# ──────────────────────────────────────────────
async def send(svc=None, url="https://hooks.merchant.example/alerts", **kwargs):
    svc = svc or WebhookService()
    with patch.object(svc, "_sleep", new_callable=AsyncMock):
        return await svc.send_alert(webhook_url=url, alert_title="Price drop", alert_message="Widget -25%", **kwargs)


class TestOrdinaryWebhooks:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("url", "requested"),
        [
            ("https://hooks.merchant.example/alerts", "https://hooks.merchant.example/alerts"),
            ("http://hooks.merchant.example/alerts?key=1", "http://hooks.merchant.example/alerts?key=1"),
            ("https://HOOKS.Merchant.Example/alerts/", "https://hooks.merchant.example/alerts/"),
            ("https://hooks.merchant.example:8443/alerts", "https://hooks.merchant.example:8443/alerts"),
            ("https://bücher.example/hook", "https://xn--bcher-kva.example/hook"),
        ],
    )
    async def test_a_merchant_webhook_is_posted_to_the_address_that_was_checked(self, dns, net, url, requested):
        dns.answers("xn--bcher-kva.example", [PUBLIC])
        net.handler = lambda request: answer(200, "ok")

        result = await send(url=url, webhook_secret="s3cret", alert_id="a-1")

        assert result == WebhookResult(success=True, status_code=200)
        assert net.urls == [requested]
        assert net.addresses == [PUBLIC]
        request = net.requests[0]
        assert request.method == "POST"
        assert request.headers["user-agent"] == "SSP-Webhook/1.0"
        assert request.headers["content-type"] == "application/json"
        assert request.headers["accept-encoding"] == "identity"
        assert json.loads(net.bodies[0])["alert"]["id"] == "a-1"

    @pytest.mark.asyncio
    async def test_a_url_that_is_not_text_is_refused(self, net):
        result = await send(url=12345)

        assert result.error == webhook_service.URL_REFUSED
        assert net.requests == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("secret", [12345, {"key": "value"}, ["s"], "s3cret\ud800"], ids=repr)
    async def test_a_secret_that_is_not_text_is_refused_and_nothing_is_sent(self, dns, net, secret):
        # channel_settings is a free-form dict: the secret in it may be anything.
        result = await send(webhook_secret=secret)

        assert result == WebhookResult(success=False, error=webhook_service.SECRET_REFUSED)
        assert dns.lookups == []
        assert net.requests == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("secret", [None, "", "s3cret", "clé-ünïcode"])
    async def test_a_text_secret_or_none_is_used_as_before(self, net, secret):
        net.handler = lambda request: answer(200)

        result = await send(webhook_secret=secret)

        assert result.success is True
        signed = "x-ssp-signature" in net.requests[0].headers
        assert signed is bool(secret)
        if secret:
            expected = hmac.new(secret.encode("utf-8"), net.bodies[0], hashlib.sha256).hexdigest()
            assert net.requests[0].headers["x-ssp-signature"] == f"sha256={expected}"


class TestOnlyPublicAddressesAreContacted:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:8080/hook",
            "http://localhost/hook",
            "http://10.0.0.5/hook",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]:9000/",
            "http://[::ffff:10.0.0.5]/",
            "https://internal.merchant.example/hook",
            "ftp://hooks.merchant.example/hook",
        ],
    )
    async def test_an_internal_or_non_http_url_is_never_contacted_nor_retried(self, dns, net, fetches, url):
        dns.answers("localhost", ["127.0.0.1"])
        dns.answers("internal.merchant.example", ["172.16.0.9"])

        result = await send(url=url)

        assert result.success is False
        assert result.error == webhook_service.URL_REFUSED
        assert net.requests == []
        assert fetches.call_count == 1

    @pytest.mark.asyncio
    async def test_webhook_names_are_looked_up_on_threads_of_their_own(self, dns, net):
        net.handler = lambda request: answer(200)

        await send()

        assert len(dns.threads) == 1
        assert dns.threads[0].startswith("webhook-dns")

    @pytest.mark.asyncio
    async def test_a_name_that_does_not_resolve_is_refused(self, dns, net, fetches):
        result = await send(url="https://nowhere.example/hook")

        assert result.error == webhook_service.HOST_UNRESOLVED
        assert dns.lookups == ["nowhere.example"]
        assert net.requests == []
        assert fetches.call_count == 1

    @pytest.mark.asyncio
    async def test_a_name_whose_second_answer_is_internal_is_contacted_only_at_the_address_checked(self, dns, net):
        dns.answers("hooks.merchant.example", [PUBLIC], ["10.0.0.5"])
        net.handler = lambda request: answer(503)  # every attempt looks the name up once

        result = await send()

        assert dns.lookups == ["hooks.merchant.example", "hooks.merchant.example"]
        assert net.addresses == [PUBLIC]  # the second attempt was refused before anything was sent
        assert result.error == webhook_service.URL_REFUSED

    @pytest.mark.asyncio
    async def test_one_lookup_per_attempt_and_the_request_goes_to_its_answer(self, dns, net):
        dns.answers("hooks.merchant.example", [PUBLIC], ["10.0.0.5"])
        net.handler = lambda request: answer(204)

        result = await send()

        assert result.success is True
        assert dns.lookups == ["hooks.merchant.example"]
        assert net.addresses == [PUBLIC]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("location", ["http://10.0.0.5/admin", "http://127.0.0.1:6379/", "/elsewhere"])
    async def test_a_redirect_is_not_followed(self, net, location):
        net.handler = lambda request: httpx.Response(307, headers=[(b"Location", location.encode())])

        result = await send()

        assert result.error == "HTTP 307"
        assert net.addresses == [PUBLIC] * 3  # three attempts, every one to the checked address

    @pytest.mark.asyncio
    @pytest.mark.parametrize("location", ["http:127.0.0.1/", "http:\\\\127.0.0.1\\"])
    async def test_a_redirect_to_a_location_httpx_cannot_complete_is_refused_once(self, net, fetches, location):
        # A POST is not redirected, but httpx reads the Location all the same, and completes one
        # with a scheme and no host with the requested host: no URL here. core.safe_fetch
        # refuses such an answer, and a refused answer is not sent again (it was taken for a
        # failed connection: three attempts).
        net.handler = lambda request: httpx.Response(307, headers=[(b"Location", location.encode())])

        result = await send()

        assert result == WebhookResult(success=False, error=webhook_service.RESPONSE_REFUSED)
        assert net.addresses == [PUBLIC]
        assert fetches.call_count == 1


class TestTheAnswerIsBoundedAndNeverReported:
    @pytest.mark.asyncio
    async def test_an_answer_over_the_bound_is_refused_and_not_sent_again(self, net):
        net.handler = lambda request: answer(200, "x" * (webhook_service.MAX_RESPONSE_BYTES + 1))

        result = await send()

        assert result.error == webhook_service.RESPONSE_REFUSED
        assert len(net.requests) == 1  # it may have been delivered: no second copy

    @pytest.mark.asyncio
    async def test_an_answer_within_the_bound_is_success(self, net):
        net.handler = lambda request: answer(200, "x" * webhook_service.MAX_RESPONSE_BYTES)

        result = await send()

        assert result.success is True

    @pytest.mark.asyncio
    async def test_neither_the_answer_nor_an_exceptions_text_is_reported(self, net):
        net.handler = in_turn(
            answer(500, "secret internal page"),
            httpx.RemoteProtocolError("illegal status line: b'SSH-2.0-OpenSSH secret'"),
            RuntimeError("secret detail"),
        )

        result = await send()

        assert result.error == webhook_service.UNEXPECTED
        assert "secret" not in result.error

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("failure", "expected"),
        [
            (lambda request: answer(500, "secret"), "HTTP 500"),
            (raising(httpx.RemoteProtocolError("secret line")), webhook_service.CONNECTION_FAILED),
            (raising(httpx.ReadTimeout("secret timeout")), webhook_service.TIMED_OUT),
        ],
    )
    async def test_each_failure_is_a_fixed_message(self, net, failure, expected):
        net.handler = failure

        result = await send()

        assert result.error == expected

    @pytest.mark.asyncio
    async def test_each_attempt_has_one_deadline(self, net):
        svc = WebhookService()
        svc.timeout = 0.2
        svc.max_retries = 1

        async def never_answers(request):
            await asyncio.sleep(5)
            return answer(200)

        net.handler = never_answers
        started = time.monotonic()

        result = await send(svc)

        assert result.error == webhook_service.TIMED_OUT
        assert len(net.requests) == 2
        assert time.monotonic() - started < 2.0

    @pytest.mark.asyncio
    async def test_an_attempt_ends_at_its_deadline(self, net, fetches):
        svc = WebhookService()
        svc.timeout = 0.4
        svc.max_retries = 0

        async def never_answers(request):
            await asyncio.sleep(5)
            return answer(200)

        net.handler = never_answers
        started = time.monotonic()

        result = await send(svc)

        elapsed = time.monotonic() - started
        assert result.error == webhook_service.TIMED_OUT
        assert fetches.call_args.kwargs["deadline"] == svc.timeout
        assert 0.8 * svc.timeout <= elapsed < 1.5 * svc.timeout

    def test_the_bound_is_the_one_chosen(self):
        assert webhook_service.MAX_RESPONSE_BYTES == 1024 * 1024
