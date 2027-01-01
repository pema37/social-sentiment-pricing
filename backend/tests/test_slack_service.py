"""
Tests for services/notification/slack_service.py

SlackService with webhook — SlackResult dataclass, send_alert, payload builder.

send_alert posts through core.safe_fetch's PinnedTransport to Slack's own webhook hosts
only (2026-12-01), and its tests drive that real request: host names resolve from a
table (any other name does not resolve: no real resolver is asked) and requests reach a
stand-in for the wire. Where the tests read what httpx's client.post was called with,
they read what reached the wire (`slack.post`: the URL requested, and the JSON body).

Also pinned: only https URLs on Slack's webhook hosts are posted to, nothing is looked up
or sent for any other; a name whose second answer is internal is contacted only at the
address checked; an unresolvable name is refused; no redirect is followed; of an error
answer at most 64 bytes are read, and only an error code Slack documents is reported.
"""

import asyncio
import gzip
import json
import socket
import sys
import threading
import time
from dataclasses import fields
from unittest.mock import MagicMock, patch

import httpx
import pytest

# ── Import isolation ──────────────────────────────────────────────
_saved = {}
_to_mock = ["core.config"]
for _m in _to_mock:
    _saved[_m] = sys.modules.get(_m)

_settings = MagicMock()
_settings.SLACK_WEBHOOK_URL = "https://hooks.slack.com/services/T00/B00/xxx"
_config_mod = MagicMock()
_config_mod.settings = _settings
sys.modules["core.config"] = _config_mod

import services.notification.slack_service as slack_service
from services.notification.slack_service import SlackResult, SlackService

for _m in _to_mock:
    if _saved[_m] is None:
        sys.modules.pop(_m, None)
    else:
        sys.modules[_m] = _saved[_m]
del _m, _saved

SVC_MOD = "services.notification.slack_service"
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
    for name in ("hooks.slack.com", "hooks.slack-gov.com"):
        resolver.answers(name, [PUBLIC])
    with patch("core.url_validation.socket.getaddrinfo", side_effect=resolver.getaddrinfo):
        yield resolver


class Network:
    """The wire under PinnedTransport: answers with `handler`; a request while none is set fails the test."""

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


class _Posts:
    """
    The requests that reached Slack, read the way the earlier tests read httpx's
    client.post: call_args[0][0] is the URL posted to, call_args[1]["json"] the body
    when it was sent as JSON (Content-Type: application/json, a JSON document).
    """

    def __init__(self, network: Network):
        self._network = network

    @property
    def call_count(self) -> int:
        return len(self._network.requests)

    def assert_called_once(self) -> None:
        assert self.call_count == 1, f"posted {self.call_count} times"

    @property
    def call_args(self):
        request, body = self._network.requests[-1], self._network.bodies[-1]
        kwargs = {"headers": request.headers, "content": body}
        if request.headers.get("content-type") == "application/json":
            kwargs["json"] = json.loads(body)
        return ((self._network.urls[-1],), kwargs)


class _Slack:
    def __init__(self, network: Network):
        self.post = _Posts(network)


@pytest.fixture
def slack(net):
    return _Slack(net)


def answer(status_code: int, text: str = "") -> httpx.Response:
    return httpx.Response(status_code, text=text)


def raising(exception: BaseException):
    def handler(request):
        raise exception

    return handler


class _CountingStream(httpx.AsyncByteStream):
    """A body of `chunks` pieces of 1 KiB; counts how many pieces were read."""

    def __init__(self, first: bytes, chunks: int):
        self.first, self.chunks, self.read = first, chunks, 0

    async def __aiter__(self):
        for index in range(self.chunks):
            self.read += 1
            yield self.first if index == 0 else b"x" * 1024


# ──────────────────────────────────────────────
# SlackResult dataclass
# ──────────────────────────────────────────────
class TestSlackResult:
    def test_success(self):
        r = SlackResult(success=True)
        assert r.success is True
        assert r.error is None

    def test_failure(self):
        r = SlackResult(success=False, error="timeout")
        assert r.success is False
        assert r.error == "timeout"

    def test_defaults(self):
        r = SlackResult(success=True)
        assert r.error is None

    def test_field_count(self):
        assert len(fields(SlackResult)) == 2


# ──────────────────────────────────────────────
# SlackService — init
# ──────────────────────────────────────────────
class TestSlackServiceInit:
    def test_reads_default_webhook_url(self):
        with patch(f"{SVC_MOD}.settings") as mock_s:
            mock_s.SLACK_WEBHOOK_URL = "https://hooks.slack.com/test"
            svc = SlackService()
            assert svc.default_webhook_url == "https://hooks.slack.com/test"

    def test_timeout_default(self):
        with patch(f"{SVC_MOD}.settings") as mock_s:
            mock_s.SLACK_WEBHOOK_URL = ""
            svc = SlackService()
            assert svc.timeout == 10.0


# ──────────────────────────────────────────────
# SlackService — send_alert
#
# Inputs changed (2026-12-01): these tests replaced httpx.AsyncClient; send_alert now
# posts through core.safe_fetch.PinnedTransport, so they answer on the stand-in wire
# instead (the same statuses, bodies and exceptions) and read the post from `slack.post`
# (what reached the wire) where they read mock_client.post. hooks.slack.com resolves
# from the table. The URLs https://custom.com/hook and https://default.com(/hook) became
# Slack webhook URLs: only Slack's webhook hosts are posted to now. The assertions are
# unchanged.
# ──────────────────────────────────────────────
class TestSendAlert:
    def _make_service(self, webhook_url="https://hooks.slack.com/test"):
        with patch(f"{SVC_MOD}.settings") as mock_s:
            mock_s.SLACK_WEBHOOK_URL = webhook_url
            return SlackService()

    @pytest.mark.asyncio
    async def test_no_url_returns_failure(self):
        svc = self._make_service(webhook_url="")
        result = await svc.send_alert(
            alert_title="T",
            alert_message="M",
            webhook_url=None,
        )
        assert result.success is False
        assert "No Slack webhook URL" in result.error

    @pytest.mark.asyncio
    async def test_no_url_both_none_and_empty(self):
        svc = self._make_service(webhook_url=None)
        result = await svc.send_alert(alert_title="T", alert_message="M")
        assert result.success is False

    @pytest.mark.asyncio
    async def test_uses_provided_webhook_url(self, net, slack):
        svc = self._make_service(webhook_url="https://hooks.slack.com/services/T0/B0/default")
        net.handler = lambda request: answer(200, "ok")

        await svc.send_alert(
            alert_title="T",
            alert_message="M",
            webhook_url="https://hooks.slack.com/services/T1/B1/custom",
        )

        slack.post.assert_called_once()
        call_args = slack.post.call_args
        assert call_args[0][0] == "https://hooks.slack.com/services/T1/B1/custom"

    @pytest.mark.asyncio
    async def test_falls_back_to_default_url(self, net, slack):
        svc = self._make_service(webhook_url="https://hooks.slack.com/services/T0/B0/default")
        net.handler = lambda request: answer(200, "ok")

        await svc.send_alert(alert_title="T", alert_message="M")

        call_args = slack.post.call_args
        assert call_args[0][0] == "https://hooks.slack.com/services/T0/B0/default"

    @pytest.mark.asyncio
    async def test_success_200(self, net):
        svc = self._make_service()
        net.handler = lambda request: answer(200, "ok")

        result = await svc.send_alert(alert_title="T", alert_message="M")

        assert result.success is True
        assert result.error is None

    @pytest.mark.asyncio
    async def test_non_200_returns_failure(self, net):
        svc = self._make_service()
        net.handler = lambda request: answer(403, "invalid_token")

        result = await svc.send_alert(alert_title="T", alert_message="M")

        assert result.success is False
        assert "403" in result.error
        assert "invalid_token" in result.error

    @pytest.mark.asyncio
    async def test_timeout_returns_failure(self, net):
        svc = self._make_service()
        net.handler = raising(httpx.TimeoutException("timed out"))

        result = await svc.send_alert(alert_title="T", alert_message="M")

        assert result.success is False
        assert "timed out" in result.error

    @pytest.mark.asyncio
    async def test_generic_exception_returns_failure(self, net):
        svc = self._make_service()
        net.handler = raising(Exception("network error"))

        result = await svc.send_alert(alert_title="T", alert_message="M")

        assert result.success is False
        assert "network error" in result.error

    @pytest.mark.asyncio
    async def test_posts_json_payload(self, net, slack):
        svc = self._make_service()
        net.handler = lambda request: answer(200, "ok")

        await svc.send_alert(alert_title="T", alert_message="M")

        call_kwargs = slack.post.call_args[1]
        assert "json" in call_kwargs
        payload = call_kwargs["json"]
        assert "blocks" in payload
        assert "text" in payload

    @pytest.mark.asyncio
    async def test_passes_alert_data(self, net, slack):
        svc = self._make_service()
        net.handler = lambda request: answer(200, "ok")

        await svc.send_alert(
            alert_title="T",
            alert_message="M",
            alert_data={"product": "Widget"},
        )

        payload = slack.post.call_args[1]["json"]
        # Should have a section with fields
        section_types = [b["type"] for b in payload["blocks"]]
        assert "section" in section_types
        product = {"type": "mrkdwn", "text": "*product:*\nWidget", "verbatim": True}
        assert product in payload["blocks"][2]["fields"]


# ──────────────────────────────────────────────
# SlackService — only Slack, through core.safe_fetch
# ──────────────────────────────────────────────
async def send(url="https://hooks.slack.com/services/T1/B1/abc", default=""):
    with patch(f"{SVC_MOD}.settings") as mock_s:
        mock_s.SLACK_WEBHOOK_URL = default
        svc = SlackService()
    return await svc.send_alert(alert_title="Price drop", alert_message="Widget -25%", webhook_url=url)


class TestSlackWebhooks:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("url", "requested"),
        [
            ("https://hooks.slack.com/services/T1/B1/abc", "https://hooks.slack.com/services/T1/B1/abc"),
            ("https://HOOKS.SLACK.COM/services/T1/B1/abc", "https://hooks.slack.com/services/T1/B1/abc"),
            ("https://hooks.slack.com:443/workflows/T1/A1/1/abc", "https://hooks.slack.com/workflows/T1/A1/1/abc"),
            ("https://hooks.slack-gov.com/services/T1/B1/abc", "https://hooks.slack-gov.com/services/T1/B1/abc"),
            (" https://hooks.slack.com/triggers/T1/1/abc\n", "https://hooks.slack.com/triggers/T1/1/abc"),
        ],
    )
    async def test_a_slack_webhook_is_posted_to_the_address_that_was_checked(self, dns, net, url, requested):
        net.handler = lambda request: answer(200, "ok")

        result = await send(url)

        assert result == SlackResult(success=True)
        assert net.urls == [requested]
        assert net.addresses == [PUBLIC]
        request = net.requests[0]
        assert request.method == "POST"
        assert request.extensions["sni_hostname"] == requested.split("/")[2]
        assert request.headers["content-type"] == "application/json"
        assert request.headers["accept-encoding"] == "identity"
        assert json.loads(net.bodies[0])["text"].endswith("Price drop: Widget -25%")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "https://custom.com/hook",
            "http://hooks.slack.com/services/T1/B1/abc",
            "https://hooks.slack.com.attacker.example/services/x",
            "https://attacker.example/hooks.slack.com/services/x",
            "https://hooks.slack.com@attacker.example/services/x",
            "https://user:password@hooks.slack.com/services/x",
            "https://hooks.slack.com:8443/services/x",
            "https://127.0.0.1/services/x",
            "https://[::1]/services/x",
            "https://hooks.slack.com/services/é",
            "https://hooks.slack.com/" + "a" * 3000,
            "hooks.slack.com/services/T1/B1/abc",
            "https://[hooks.slack.com/",
            "javascript:alert(1)",
            12345,
        ],
    )
    async def test_anything_but_a_slack_webhook_url_is_refused_before_any_lookup(self, dns, net, url):
        result = await send(url)

        assert result == SlackResult(success=False, error=slack_service.NOT_A_SLACK_URL)
        assert dns.lookups == []
        assert net.requests == []

    @pytest.mark.asyncio
    async def test_a_name_whose_second_answer_is_internal_is_contacted_only_at_the_address_checked(self, dns, net):
        dns.answers("hooks.slack.com", [PUBLIC], ["10.0.0.5"])
        net.handler = lambda request: answer(200, "ok")

        first = await send()
        second = await send()

        assert first.success is True
        assert second == SlackResult(success=False, error=slack_service.ADDRESS_REFUSED)
        assert dns.lookups == ["hooks.slack.com", "hooks.slack.com"]  # one per send
        assert net.addresses == [PUBLIC]

    @pytest.mark.asyncio
    async def test_slack_names_are_looked_up_on_threads_of_their_own(self, dns, net):
        net.handler = lambda request: answer(200, "ok")

        await send()

        assert len(dns.threads) == 1
        assert dns.threads[0].startswith("slack-dns")

    @pytest.mark.asyncio
    async def test_a_name_that_does_not_resolve_is_refused(self, dns, net):
        dns.table.clear()

        result = await send()

        assert result.error == slack_service.HOST_UNRESOLVED
        assert dns.lookups == ["hooks.slack.com"]
        assert net.requests == []

    @pytest.mark.asyncio
    async def test_a_redirect_is_not_followed(self, net):
        net.handler = lambda request: httpx.Response(302, headers=[(b"Location", b"http://10.0.0.5/")])

        result = await send()

        assert result.error == "Slack returned status 302"
        assert net.addresses == [PUBLIC]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status_code", "body", "error"),
        [
            (400, "invalid_payload", "Slack returned status 400: invalid_payload"),
            (404, "no_service\n", "Slack returned status 404: no_service"),
            (410, "channel_is_archived", "Slack returned status 410: channel_is_archived"),
            (500, "<html>internal page with a secret</html>", "Slack returned status 500"),
            (403, "invalid_token" + " " * 100, "Slack returned status 403"),
            (403, "not_a_code_slack_documents", "Slack returned status 403"),
            (502, "", "Slack returned status 502"),
        ],
    )
    async def test_only_an_error_code_slack_documents_is_reported(self, net, status_code, body, error):
        net.handler = lambda request: answer(status_code, body)

        result = await send()

        assert result == SlackResult(success=False, error=error)

    @pytest.mark.asyncio
    async def test_of_an_error_answer_at_most_its_first_bytes_are_read(self, net):
        stream = _CountingStream(b"invalid_token", chunks=1000)
        net.handler = lambda request: httpx.Response(403, stream=stream)

        result = await send()

        assert result.error == "Slack returned status 403"  # over 64 bytes: no code
        assert stream.read <= 2

    @pytest.mark.asyncio
    async def test_the_body_of_a_success_is_not_read(self, net):
        stream = _CountingStream(b"ok", chunks=1000)
        net.handler = lambda request: httpx.Response(200, stream=stream)

        result = await send()

        assert result.success is True
        assert stream.read == 0

    @pytest.mark.asyncio
    async def test_one_deadline_covers_the_request(self, net):
        async def never_answers(request):
            await asyncio.sleep(5)
            return answer(200, "ok")

        net.handler = never_answers
        with patch(f"{SVC_MOD}.settings") as mock_s:
            mock_s.SLACK_WEBHOOK_URL = ""
            svc = SlackService()
        svc.timeout = 0.4
        started = time.monotonic()

        result = await svc.send_alert(alert_title="T", alert_message="M", webhook_url="https://hooks.slack.com/x")

        elapsed = time.monotonic() - started
        assert result.error == slack_service.TIMED_OUT
        assert 0.8 * svc.timeout <= elapsed < 1.5 * svc.timeout

    @pytest.mark.asyncio
    async def test_a_compressed_error_answer_is_not_inflated(self, net):
        # identity was asked for: a gzip answer is not read at all, so no code from it
        net.handler = lambda request: httpx.Response(
            403, headers={"Content-Encoding": "gzip"}, content=gzip.compress(b"invalid_token")
        )

        result = await send()

        assert result == SlackResult(success=False, error="Slack returned status 403")

    @pytest.mark.asyncio
    async def test_a_slack_host_written_with_its_final_dot_is_posted_to(self, dns, net):
        dns.answers("hooks.slack.com.", [PUBLIC])  # the same name to a resolver, written in full
        net.handler = lambda request: answer(200, "ok")

        result = await send("https://hooks.slack.com./services/T1/B1/abc")

        assert result.success is True
        assert dns.lookups == ["hooks.slack.com."]
        assert net.addresses == [PUBLIC]
        assert net.requests[0].extensions["sni_hostname"] == "hooks.slack.com"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("location", ["http:127.0.0.1/", "http:\\\\127.0.0.1\\"])
    async def test_a_redirect_to_a_location_httpx_cannot_read_is_refused(self, net, location):
        net.handler = lambda request: httpx.Response(302, headers=[(b"Location", location.encode())])

        result = await send()

        assert result == SlackResult(success=False, error=slack_service.RESPONSE_REFUSED)
        assert net.addresses == [PUBLIC]

    @pytest.mark.asyncio
    async def test_neither_an_exceptions_text_nor_the_answer_is_reported(self, net, caplog):
        net.handler = raising(httpx.RemoteProtocolError("illegal status line: b'SSH-2.0-OpenSSH secret'"))

        result = await send()

        assert result.error == slack_service.NETWORK_ERROR
        assert "secret" not in result.error
        assert "Slack send failed (RemoteProtocolError)" in caplog.text
        assert "secret" not in caplog.text

    def test_the_hosts_and_bounds_are_the_ones_chosen(self):
        assert frozenset({"hooks.slack.com", "hooks.slack-gov.com"}) == slack_service.SLACK_WEBHOOK_HOSTS
        assert slack_service.MAX_SLACK_ERROR_BYTES == 64
        assert slack_service.MAX_SLACK_URL_LENGTH == 2048


# ──────────────────────────────────────────────
# SlackService — _build_payload
# ──────────────────────────────────────────────
class TestBuildPayload:
    def _make_service(self):
        with patch(f"{SVC_MOD}.settings") as mock_s:
            mock_s.SLACK_WEBHOOK_URL = "https://test.com"
            return SlackService()

    def test_returns_dict(self):
        svc = self._make_service()
        result = svc._build_payload("T", "M", "medium", None)
        assert isinstance(result, dict)

    def test_has_blocks_key(self):
        svc = self._make_service()
        result = svc._build_payload("T", "M", "medium", None)
        assert "blocks" in result

    def test_has_fallback_text(self):
        svc = self._make_service()
        result = svc._build_payload("My Alert", "Body text", "medium", None)
        assert "text" in result
        assert "My Alert" in result["text"]
        assert "Body text" in result["text"]

    def test_header_block(self):
        svc = self._make_service()
        result = svc._build_payload("My Alert", "M", "medium", None)
        header = result["blocks"][0]
        assert header["type"] == "header"
        assert "My Alert" in header["text"]["text"]

    def test_section_block_with_message(self):
        svc = self._make_service()
        result = svc._build_payload("T", "Alert body", "medium", None)
        section = result["blocks"][1]
        assert section["type"] == "section"
        assert "Alert body" in section["text"]["text"]

    def test_context_block(self):
        svc = self._make_service()
        result = svc._build_payload("T", "M", "high", None)
        # Context is after header + section (index 2 when no data)
        context = result["blocks"][2]
        assert context["type"] == "context"
        assert "HIGH" in context["elements"][0]["text"]
        assert "*Source:* ActualPrice" in context["elements"][0]["text"]

    def test_divider_at_end(self):
        svc = self._make_service()
        result = svc._build_payload("T", "M", "medium", None)
        assert result["blocks"][-1]["type"] == "divider"

    def test_severity_emoji_low(self):
        svc = self._make_service()
        result = svc._build_payload("T", "M", "low", None)
        header_text = result["blocks"][0]["text"]["text"]
        assert "ℹ️" in header_text

    def test_severity_emoji_medium(self):
        svc = self._make_service()
        result = svc._build_payload("T", "M", "medium", None)
        header_text = result["blocks"][0]["text"]["text"]
        assert "⚠️" in header_text

    def test_severity_emoji_high(self):
        svc = self._make_service()
        result = svc._build_payload("T", "M", "high", None)
        header_text = result["blocks"][0]["text"]["text"]
        assert "🔴" in header_text

    def test_severity_emoji_critical(self):
        svc = self._make_service()
        result = svc._build_payload("T", "M", "critical", None)
        header_text = result["blocks"][0]["text"]["text"]
        assert "🚨" in header_text

    def test_severity_emoji_unknown_defaults(self):
        svc = self._make_service()
        result = svc._build_payload("T", "M", "unknown", None)
        header_text = result["blocks"][0]["text"]["text"]
        assert "⚠️" in header_text

    def test_case_insensitive_severity(self):
        svc = self._make_service()
        result = svc._build_payload("T", "M", "HIGH", None)
        header_text = result["blocks"][0]["text"]["text"]
        assert "🔴" in header_text

    def test_with_alert_data(self):
        svc = self._make_service()
        data = {"product": "Widget", "change": "-25%"}
        result = svc._build_payload("T", "M", "medium", data)

        # Data section should be inserted at index 2
        data_section = result["blocks"][2]
        assert data_section["type"] == "section"
        assert "fields" in data_section
        assert len(data_section["fields"]) == 2

    def test_alert_data_field_format(self):
        svc = self._make_service()
        data = {"product": "Widget"}
        result = svc._build_payload("T", "M", "medium", data)

        field = result["blocks"][2]["fields"][0]
        assert field["type"] == "mrkdwn"
        assert "*product:*" in field["text"]
        assert "Widget" in field["text"]

    def test_alert_data_max_10_fields(self):
        svc = self._make_service()
        data = {f"key{i}": f"val{i}" for i in range(15)}
        result = svc._build_payload("T", "M", "medium", data)

        data_section = result["blocks"][2]
        assert len(data_section["fields"]) == 10

    def test_without_alert_data_no_fields_section(self):
        svc = self._make_service()
        result = svc._build_payload("T", "M", "medium", None)

        types = [b["type"] for b in result["blocks"]]
        # Should be: header, section, context, divider
        assert types == ["header", "section", "context", "divider"]

    def test_with_data_block_order(self):
        svc = self._make_service()
        data = {"k": "v"}
        result = svc._build_payload("T", "M", "medium", data)

        types = [b["type"] for b in result["blocks"]]
        # Should be: header, section(msg), section(fields), context, divider
        assert types == ["header", "section", "section", "context", "divider"]

    def test_empty_alert_data(self):
        svc = self._make_service()
        result = svc._build_payload("T", "M", "medium", {})
        # Empty dict is truthy in Python... wait, no it's falsy
        types = [b["type"] for b in result["blocks"]]
        assert types == ["header", "section", "context", "divider"]
