"""
Tests for core/safe_fetch.py: the one guarded fetch for every URL a user, a prospect or
a remote host can influence.

What is pinned here, beyond what tests/test_prospect_audit.py drives through the
prospect service:

  * the connection goes to the address that was checked, with the name in the Host
    header and in SNI, and the certificate is verified against the name; redirects are
    resolved against the URL requested, never the address; there is no second lookup for
    a DNS server to answer differently (real sockets on 127.0.0.1, and at the transport);
  * a lookup that fails, raises, times out or answers nothing is a refusal, and lookups
    run on threads of their own;
  * an internationalised name is converted once and that spelling is used everywhere;
  * GET and POST, caller headers from an allow-list kept to the caller's origin, a host
    allow-list, per-call limits, the JSON helper and its bound;
  * TLS post-handshake floods (session tickets, KeyUpdates, TLS 1.2 HelloRequests) are
    refused after a bounded read, and honest TLS 1.2 and 1.3 stores are still read, a
    redirect chain of TLS hops with large certificates included;
  * a redirect's Location is checked before httpx reads it: httpx converts the host it
    names, at a cost quadratic in a label's length; and before urllib parses it, as is
    every URL requested: urllib normalises a non-ASCII host part in quadratic time;
  * no cookie a remote sets is parsed or sent back by fetch(), and no answer leaves
    PinnedTransport with a Set-Cookie2 header (http.cookiejar parses one in quadratic
    time); FetchResult.text() decodes in linear time whatever charset the answer names;
  * a name with thousands of addresses costs the event loop nothing; lookups stuck in one
    LookupPool leave the others free;
  * PinnedTransport under a caller's own httpx client (the WooCommerce client's case), and
    every connection pool it opens is closed with it;
  * arguments a caller should not pass are refused before anything is looked up or sent.

Nothing here reaches a real resolver or leaves 127.0.0.1: names resolve from a table,
and any lookup a test did not arrange fails it.
"""

import asyncio
import codecs
import datetime
import gc
import http.cookiejar
import ipaddress
import json
import random
import socket
import ssl
import threading
import time
import unicodedata
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import idna
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, hmac, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM, ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDFExpand
from cryptography.x509.oid import NameOID

import core.safe_fetch as safe_fetch
import core.url_validation as url_validation

PUBLIC = "93.184.216.34"
OTHER_PUBLIC = "93.184.216.35"
PUBLIC_V6 = "2606:4700:4700::1111"
ONE_PRODUCT = {"products": [{"title": "Test Product", "variants": [{"price": "29.99", "sku": "TEST-001"}]}]}
# 5,000 different CJK ideographs, all valid in IDNA 2008: one label the idna package (3.11,
# pinned in requirements-lock.txt) took about 7 s to convert, its time quadratic in the length.
LONG_LABEL = "".join(chr(0x4E00 + i) for i in range(5000))
UE = "\N{LATIN SMALL LETTER U WITH DIAERESIS}"


@contextmanager
def idna_inputs():
    """Every string handed to the idna package (by httpx or by core.url_validation) while active."""
    seen: list[str] = []
    encode, decode = idna.encode, idna.decode

    def recording_encode(s, *args, **kwargs):
        seen.append(s)
        return encode(s, *args, **kwargs)

    def recording_decode(s, *args, **kwargs):
        seen.append(s)
        return decode(s, *args, **kwargs)

    with patch("idna.encode", side_effect=recording_encode), patch("idna.decode", side_effect=recording_decode):
        yield seen


@contextmanager
def nfkc_inputs():
    """Every string that is not ASCII handed to unicodedata.normalize while active (urllib normalises a non-ASCII host part)."""
    seen: list[str] = []
    normalize = unicodedata.normalize

    def recording(form, text):
        if not text.isascii():
            seen.append(text)
        return normalize(form, text)

    with patch.object(unicodedata, "normalize", side_effect=recording):
        yield seen


def costly_marks(count: int) -> str:
    """
    `count` characters, none of them ASCII, that cost NFKC the most there is: U+0344 and
    U+0F75 each stand for two combining marks, and come in the order that canonical
    reordering (an insertion sort) takes longest to put right. 8,160 of them in a host
    part cost urllib 0.7 s per parse.
    """
    first = 3 * count // 7
    return "\N{COMBINING GREEK DIALYTIKA TONOS}" * first + "\N{TIBETAN VOWEL SIGN UU}" * (count - first)


def public_addresses(count: int) -> list[str]:
    """`count` different public IPv4 addresses."""
    return [f"{20 + i // 65536}.{i // 256 % 256}.{i % 256}.1" for i in range(count)]


# ── Names, from a table ───────────────────────────────────────────────────────


class Resolver:
    """
    Name resolution from a table, in place of getaddrinfo(). An entry is a list of
    answers, one per lookup, the last one repeating: a name can answer differently each
    time it is asked, as a hostile DNS server would. An answer is a list of addresses or
    an exception. Every lookup is recorded, with the thread it ran on.
    """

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
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer):
            return answer(host)
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 0, 0, 0))
            if ":" in address
            else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))
            for address in answer
        ]


@pytest.fixture(autouse=True)
def dns():
    """Every lookup goes to the table; a name a test did not put there does not resolve."""
    resolver = Resolver()
    with patch("core.url_validation.socket.getaddrinfo", side_effect=resolver.getaddrinfo):
        yield resolver


@pytest.fixture
def gc_paused():
    """
    For a test that bounds the CPU time of what it runs: the garbage collector does not
    run meanwhile. A full collection of a long test session's objects takes about 0.1 s,
    and one that falls due inside the measured stretch would be counted as the code's work.
    """
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


# ── The network underneath the pinning ────────────────────────────────────────


def requested_url(request: httpx.Request) -> str:
    """The URL a request was sent for: it goes to the checked address, and its Host header names the host."""
    return f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode('ascii')}"


class ClosingMockTransport(httpx.MockTransport):
    """A MockTransport that notes when it is closed, as a pool of connections would close them."""

    def __init__(self, handler, closed: list):
        super().__init__(handler)
        self._closed = closed

    async def aclose(self) -> None:
        self._closed.append(self)
        await super().aclose()


class Network:
    """
    Stands in for the transport that opens connections (core.safe_fetch._wire_transport):
    sees each request exactly as it leaves the fetch, and answers from `handler`. Notes
    how many such transports (pools of connections) were made, and closed.
    """

    def __init__(self, handler):
        self._handler = handler
        self.requests: list[httpx.Request] = []
        self.bodies: list[bytes] = []
        self.transports_made = 0
        self.closed: list[httpx.AsyncBaseTransport] = []

    def wire(self, verify):
        assert isinstance(verify, ssl.SSLContext)
        self.transports_made += 1
        return ClosingMockTransport(self._handle, self.closed)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.bodies.append(await request.aread())
        answer = self._handler(request)
        if asyncio.iscoroutine(answer):
            answer = await answer
        return answer

    @property
    def urls(self) -> list[str]:
        return [requested_url(request) for request in self.requests]

    @property
    def addresses(self) -> list[str]:
        return [request.url.host for request in self.requests]


@contextmanager
def network(handler):
    net = Network(handler)
    with patch("core.safe_fetch._wire_transport", side_effect=net.wire):
        yield net


def ok(payload=None, **kwargs) -> httpx.Response:
    return httpx.Response(200, json=ONE_PRODUCT if payload is None else payload, **kwargs)


def redirect(location: str, status_code: int = 302) -> httpx.Response:
    return httpx.Response(status_code, headers=[(b"Location", location.encode("utf-8"))])


def in_turn(*answers):
    remaining = list(answers)
    return lambda request: remaining.pop(0)


# A Set-Cookie2 header that http.cookiejar parses in time quadratic in its length whenever
# a Set-Cookie header comes with it, whatever its policy: 96,000 bytes of "a," and a 4-byte
# UTF-8 character, which makes every copy of the text 4 bytes a character (3 s each).
HOSTILE_SET_COOKIE2 = b"a," * 47_998 + "\N{GRINNING FACE}".encode()


def setting_cookies(status_code: int, location: str | None = None) -> httpx.Response:
    """An answer that sets a cookie, and sends Set-Cookie2 headers (in two spellings) beside it."""
    headers = [
        (b"Set-Cookie", b"session=remote; Path=/"),
        (b"Set-Cookie2", HOSTILE_SET_COOKIE2),
        (b"SET-COOKIE2", b"b=1"),
    ]
    if location is not None:
        return httpx.Response(status_code, headers=[*headers, (b"Location", location.encode())])
    return httpx.Response(status_code, headers=headers, json=ONE_PRODUCT)


@contextmanager
def cookie_parsing():
    """Every header value http.cookiejar is handed to parse: ("Set-Cookie", values) or ("Set-Cookie2", values)."""
    parsed: list[tuple[str, list[str]]] = []
    parse_set_cookie, parse_set_cookie2 = http.cookiejar.parse_ns_headers, http.cookiejar.split_header_words

    def recording(kind, parse):
        def record(values):
            parsed.append((kind, list(values)))
            return parse(values)

        return record

    with (
        patch("http.cookiejar.parse_ns_headers", side_effect=recording("Set-Cookie", parse_set_cookie)),
        patch("http.cookiejar.split_header_words", side_effect=recording("Set-Cookie2", parse_set_cookie2)),
    ):
        yield parsed


# ── Real sockets on 127.0.0.1 ─────────────────────────────────────────────────


def make_certificate(directory, *names: str, stem: str | None = None) -> tuple[str, str]:
    """A throwaway self-signed certificate for `names` (host names or IP addresses)."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test store")])
    alternative_names = []
    for name in names:
        try:
            alternative_names.append(x509.IPAddress(ipaddress.ip_address(name)))
        except ValueError:
            alternative_names.append(x509.DNSName(name))
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName(alternative_names), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    stem = stem or "-".join(name.replace(":", "_") for name in names)
    certificate_file, key_file = directory / f"{stem}.pem", directory / f"{stem}.key"
    certificate_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    return str(certificate_file), str(key_file)


@contextmanager
def trusting(certificate_file: str):
    """The fetch's own TLS settings, trusting this certificate as well (a fresh context per connection set)."""

    def context():
        tls = safe_fetch._new_tls_context()
        tls.load_verify_locations(cafile=certificate_file)
        return tls

    with patch("core.safe_fetch._tls_context", side_effect=context):
        yield


@contextmanager
def loopback_is_public():
    """127.0.0.1 is let through the address check, so that a real server can stand for a public store."""
    judge = url_validation.is_public_address
    loopback = ipaddress.ip_address("127.0.0.1")

    def is_public_address(address):
        return address == loopback or judge(address)

    with patch("core.url_validation.is_public_address", side_effect=is_public_address):
        yield


def response(status: bytes, body: bytes = b"", *headers: bytes) -> bytes:
    return b"\r\n".join(
        [b"HTTP/1.1 " + status, b"Content-Length: %d" % len(body), b"Connection: close", *headers, b"", body]
    )


@asynccontextmanager
async def tls_store(certificate: tuple[str, str], respond, *, maximum_version=None, ciphers=None):
    """
    A TLS store on 127.0.0.1. For each connection it records the SNI name the client
    sent, the suite negotiated, and the request's path, Host header and body;
    `respond(send, request)` writes the answer, every send() a TLS record of its own.
    `ciphers`: the TLS 1.2 suites the store accepts, in the order it insists on.
    """
    seen = {"sni": [], "requests": [], "suites": []}
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(*certificate)
    if maximum_version is not None:
        context.maximum_version = maximum_version
    if ciphers is not None:
        context.set_ciphers(ciphers)
        context.options |= ssl.OP_CIPHER_SERVER_PREFERENCE

    def on_server_name(ssl_object, server_name, ssl_context):
        seen["sni"].append(server_name)

    context.sni_callback = on_server_name

    async def on_connection(reader, writer):
        async def send(data: bytes, *, drain: bool = True) -> None:
            writer.write(data)
            if drain:
                await writer.drain()

        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            request_line, *header_lines = head.split("\r\n")
            method, path, _version = request_line.split(" ", 2)
            headers = {}
            for line in header_lines:
                if line:
                    name, _, value = line.partition(":")
                    headers[name.strip().lower()] = value.strip()
            body = await reader.readexactly(int(headers.get("content-length", "0")))
            request = {"method": method, "path": path, "headers": headers, "body": body}
            seen["requests"].append(request)
            seen["suites"].append(writer.get_extra_info("ssl_object").cipher()[0])
            await respond(send, request)
            await writer.drain()
        except (OSError, asyncio.IncompleteReadError, ssl.SSLError):
            pass  # the client hung up, or refused the handshake
        finally:
            writer.close()

    server = await asyncio.start_server(on_connection, "127.0.0.1", 0, ssl=context)
    try:
        yield server.sockets[0].getsockname()[1], seen
    finally:
        server.close()
        await server.wait_closed()


async def json_answer(send, request):
    await send(response(b"200 OK", json.dumps(ONE_PRODUCT).encode(), b"Content-Type: application/json"))


# ═════════════════════════════════════════════════════════════════════════════
# The connection goes where the check said
# ═════════════════════════════════════════════════════════════════════════════


class TestTheCheckedAddressIsTheContactedAddress:
    @pytest.mark.asyncio
    async def test_the_request_goes_to_the_checked_address_with_the_name_in_host_and_sni(self, dns):
        dns.answers("shop.example", [PUBLIC], ["127.0.0.1"])  # a second answer would be internal

        with network(lambda request: ok()) as net:
            data = await safe_fetch.fetch_json("https://shop.example/products.json?limit=250")

        assert data == ONE_PRODUCT
        assert dns.lookups == ["shop.example"]  # once: nothing else resolves the name
        assert net.addresses == [PUBLIC]
        assert net.urls == ["https://shop.example/products.json?limit=250"]
        assert net.requests[0].extensions["sni_hostname"] == "shop.example"

    @pytest.mark.asyncio
    async def test_every_hop_is_looked_up_once_and_refused_when_its_answer_is_internal(self, dns):
        dns.answers("shop.example", [PUBLIC], ["10.0.0.5"])  # the second hop's lookup answers internal

        with network(in_turn(redirect("/next"), ok())) as net:
            with pytest.raises(safe_fetch.UnsafeUrlError):
                await safe_fetch.fetch_json("https://shop.example/start")

        assert dns.lookups == ["shop.example", "shop.example"]
        assert net.addresses == [PUBLIC]  # nothing was sent to 10.0.0.5

    @pytest.mark.asyncio
    async def test_a_redirect_is_resolved_against_the_url_not_the_address(self, dns):
        dns.answers("shop.example", [PUBLIC])

        with network(in_turn(redirect("/en/products.json"), redirect("?page=2", 307), ok())) as net:
            await safe_fetch.fetch_json("https://shop.example/products.json")

        assert net.urls == [
            "https://shop.example/products.json",
            "https://shop.example/en/products.json",
            "https://shop.example/en/products.json?page=2",
        ]
        assert [request.headers["host"] for request in net.requests] == ["shop.example"] * 3
        assert net.addresses == [PUBLIC] * 3

    @pytest.mark.asyncio
    async def test_an_ipv4_answer_is_tried_first_and_an_ipv4_mapped_one_as_ipv4(self, dns):
        dns.answers("shop.example", [PUBLIC_V6, "::ffff:" + OTHER_PUBLIC])

        with network(lambda request: ok()) as net:
            await safe_fetch.fetch_json("https://shop.example/")

        assert net.addresses == [OTHER_PUBLIC]

    @pytest.mark.asyncio
    async def test_the_next_checked_address_is_tried_only_while_no_connection_could_be_made(self, dns):
        dns.answers("shop.example", [PUBLIC, PUBLIC_V6])

        def unreachable(request):
            raise httpx.ConnectError("Network is unreachable", request=request)

        attempts = iter([unreachable, lambda request: ok()])

        with network(lambda request: next(attempts)(request)) as net:
            await safe_fetch.fetch_json("https://shop.example/")

        assert net.addresses == [PUBLIC, PUBLIC_V6]

    @pytest.mark.asyncio
    async def test_after_a_tcp_connection_a_failure_is_not_retried_elsewhere(self, dns):
        dns.answers("shop.example", [PUBLIC, OTHER_PUBLIC])

        class Stream:
            _stream = None

            async def read(self, max_bytes, timeout=None):
                return b""

        async def tls_refused(request):
            await request.extensions["trace"]("connection.connect_tcp.complete", {"return_value": Stream()})
            raise httpx.ConnectError("certificate verify failed", request=request)

        with network(tls_refused) as net:
            with pytest.raises(safe_fetch.FetchFailedError):
                await safe_fetch.fetch_json("https://shop.example/")

        assert net.addresses == [PUBLIC]


class TestOverRealSockets:
    """The production transport, a real TLS server on 127.0.0.1 standing for shop.example."""

    @pytest.mark.asyncio
    async def test_tcp_target_host_header_sni_and_certificate_are_all_the_checked_ones(self, dns, tmp_path):
        certificate = make_certificate(tmp_path, "shop.example", "www.shop.example")
        dns.answers("shop.example", ["127.0.0.1"], ["127.0.0.2"])  # any second lookup would go elsewhere

        async with tls_store(certificate, json_answer) as (port, seen):
            with trusting(certificate[0]), loopback_is_public():
                data = await safe_fetch.fetch_json(f"https://shop.example:{port}/products.json", deadline=10)

        assert data == ONE_PRODUCT
        assert dns.lookups == ["shop.example"]
        assert seen["sni"] == ["shop.example"]
        assert [request["headers"]["host"] for request in seen["requests"]] == [f"shop.example:{port}"]
        assert [request["path"] for request in seen["requests"]] == ["/products.json"]

    @pytest.mark.asyncio
    async def test_a_certificate_for_another_name_is_refused(self, dns, tmp_path):
        certificate = make_certificate(tmp_path, "other.example", "127.0.0.1")  # valid, trusted, wrong name
        dns.answers("shop.example", ["127.0.0.1"])

        async with tls_store(certificate, json_answer) as (port, seen):
            with trusting(certificate[0]), loopback_is_public():
                with pytest.raises(safe_fetch.FetchFailedError) as refused:
                    await safe_fetch.fetch_json(f"https://shop.example:{port}/products.json", deadline=10)

        causes = []
        cause = refused.value.__cause__
        while cause is not None:  # httpx's error, httpcore's, and the ssl module's under them
            causes.append(cause)
            cause = cause.__cause__ or cause.__context__
        mismatch = [cause for cause in causes if isinstance(cause, ssl.SSLCertVerificationError)]
        assert mismatch, causes
        assert "shop.example" in mismatch[0].verify_message  # checked against the name, not the address
        assert seen["sni"] == ["shop.example"]
        assert seen["requests"] == []  # no HTTP request reached a server that could not prove the name

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("location", "second_host"),
        [("/next", "shop.example"), ("https://www.shop.example:{port}/next", "www.shop.example")],
    )
    async def test_a_redirect_is_followed_to_the_name_it_gives(self, dns, tmp_path, location, second_host):
        certificate = make_certificate(tmp_path, "shop.example", "www.shop.example")
        dns.answers("shop.example", ["127.0.0.1"])
        dns.answers("www.shop.example", ["127.0.0.1"])

        async def respond(send, request):
            if request["path"] == "/start":
                target = location.format(port=request["headers"]["host"].rsplit(":", 1)[1])
                await send(response(b"302 Found", b"", b"Location: " + target.encode()))
            else:
                await json_answer(send, request)

        async with tls_store(certificate, respond) as (port, seen):
            with trusting(certificate[0]), loopback_is_public():
                data = await safe_fetch.fetch_json(f"https://shop.example:{port}/start", deadline=10)

        assert data == ONE_PRODUCT
        assert dns.lookups == ["shop.example", second_host]  # one lookup per hop
        assert seen["sni"] == ["shop.example", second_host]
        assert [request["headers"]["host"] for request in seen["requests"]] == [
            f"shop.example:{port}",
            f"{second_host}:{port}",
        ]
        assert [request["path"] for request in seen["requests"]] == ["/start", "/next"]

    @pytest.mark.asyncio
    async def test_a_name_with_a_trailing_dot_is_verified_without_it(self, dns, tmp_path):
        """
        As browsers do: SNI and the certificate check name shop.example, while the lookup
        and the Host header keep the dot. A certificate never names "shop.example.", so
        with the dot a real store's certificate failed the check.
        """
        certificate = make_certificate(tmp_path, "shop.example")
        dns.answers("shop.example.", ["127.0.0.1"])

        async with tls_store(certificate, json_answer) as (port, seen):
            with trusting(certificate[0]), loopback_is_public():
                data = await safe_fetch.fetch_json(f"https://shop.example.:{port}/products.json", deadline=10)

        assert data == ONE_PRODUCT
        assert dns.lookups == ["shop.example."]
        assert seen["sni"] == ["shop.example"]
        assert [request["headers"]["host"] for request in seen["requests"]] == [f"shop.example.:{port}"]

    @pytest.mark.asyncio
    async def test_a_redirect_chain_of_tls_hops_with_large_certificates_is_read(self, dns, tmp_path):
        """
        Every hop to another name opens a TLS connection of its own, with a full handshake
        and the whole certificate chain. Four hops with a 13 KB certificate (a shared-hosting
        certificate naming 230 hosts) used to cross the bound on TLS data that is no part of
        the answer, which allowed for one handshake per fetch; it now allows for what each
        TLS connection's own handshake read.
        """
        hosts = ["shop.example", "www.shop.example", "a.shop.example", "b.shop.example"]
        filler = [f"customer-store-number-{i:05d}.shared-hosting-example.com" for i in range(230)]
        certificate = make_certificate(tmp_path, *hosts, *filler, stem="shared-hosting")
        for host in hosts:
            dns.answers(host, ["127.0.0.1"])
        catalogue = {
            "products": [
                {"title": f"Product {i}", "body_html": "x" * 4000, "variants": [{"price": "19.99"}]} for i in range(250)
            ]
        }
        document = json.dumps(catalogue).encode()  # about 1 MB
        next_hop = {
            "/h0": ("www.shop.example", "/h1"),
            "/h1": ("a.shop.example", "/h2"),
            "/h2": ("b.shop.example", "/p"),
        }

        async def respond(send, request):
            if request["path"] in next_hop:
                host, path = next_hop[request["path"]]
                port = request["headers"]["host"].rsplit(":", 1)[1]
                await send(response(b"301 Moved Permanently", b"", f"Location: https://{host}:{port}{path}".encode()))
                return
            reply = response(b"200 OK", document, b"Content-Type: application/json")
            for start in range(0, len(reply), 16384 * 64):
                for piece in range(start, min(start + 16384 * 64, len(reply)), 16384):
                    await send(reply[piece : piece + 16384], drain=False)  # one record each
                await send(b"")

        async with tls_store(certificate, respond) as (port, seen):
            with trusting(certificate[0]), loopback_is_public():
                data = await safe_fetch.fetch_json(f"https://shop.example:{port}/h0", deadline=30)

        assert data == catalogue
        assert seen["sni"] == hosts
        assert [request["path"] for request in seen["requests"]] == ["/h0", "/h1", "/h2", "/p"]


# ═════════════════════════════════════════════════════════════════════════════
# Fail closed
# ═════════════════════════════════════════════════════════════════════════════


class TestFailClosed:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "answer",
        [
            socket.gaierror(socket.EAI_NONAME, "Name or service not known"),
            socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution"),
            UnicodeError("label empty or too long"),
            ValueError("embedded null character"),
            OSError("resolver unavailable"),
            [],
        ],
    )
    async def test_a_lookup_that_fails_raises_or_answers_nothing_is_a_refusal(self, dns, answer):
        dns.answers("shop.example", answer)

        with network(lambda request: ok()) as net:
            with pytest.raises(safe_fetch.UnresolvableHostError) as refused:
                await safe_fetch.fetch("https://shop.example/")

        assert net.requests == []
        assert refused.value.category == "unresolvable_host"
        assert isinstance(refused.value, safe_fetch.UnsafeUrlError)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "addresses",
        [
            [PUBLIC, "10.0.0.5"],
            ["10.0.0.5", PUBLIC],
            [PUBLIC_V6, "::ffff:127.0.0.1"],
            [PUBLIC, "64:ff9b::a9fe:a9fe"],  # NAT64 of 169.254.169.254
            ["::"],
        ],
    )
    async def test_one_internal_address_among_the_answers_is_enough_to_refuse(self, dns, addresses):
        dns.answers("shop.example", addresses)

        with network(lambda request: ok()) as net:
            with pytest.raises(safe_fetch.UnsafeUrlError, match="not a public internet address"):
                await safe_fetch.fetch("https://shop.example/")

        assert net.requests == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/",
            "http://[::1]/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::ffff:10.0.0.5]/",
            "http://0.0.0.0:8000/",
        ],
    )
    async def test_an_internal_ip_literal_is_refused_without_a_lookup(self, dns, url):
        with network(lambda request: ok()) as net:
            with pytest.raises(safe_fetch.UnsafeUrlError):
                await safe_fetch.fetch(url)

        assert net.requests == []
        assert dns.lookups == []

    @pytest.mark.asyncio
    async def test_lookups_run_on_threads_of_their_own(self, dns):
        dns.answers("shop.example", [PUBLIC])

        with network(lambda request: ok()):
            await safe_fetch.fetch("https://shop.example/")

        assert dns.lookups == ["shop.example"]
        assert dns.threads[0].startswith("safe-fetch-dns")

    @pytest.mark.asyncio
    async def test_stuck_lookups_leave_the_event_loops_own_threads_free(self, dns):
        """A blocked getaddrinfo() cannot be cancelled. Here it holds a lookup thread, not one httpx or anyio needs."""
        release = threading.Event()
        started = []

        def stuck(host):
            started.append(host)
            release.wait(10)
            raise socket.gaierror(socket.EAI_AGAIN, "timed out")

        dns.answers("slow.example", stuck)
        many = 40  # more than any default thread pool has threads (min(32, CPUs + 4))
        try:
            with network(lambda request: ok()):
                fetches = [
                    asyncio.create_task(safe_fetch.fetch("https://slow.example/", deadline=3)) for _ in range(many)
                ]
                async with asyncio.timeout(5):
                    while len(started) < safe_fetch.LOOKUP_THREADS:
                        await asyncio.sleep(0.01)
                # Every lookup thread is stuck; the default pool must still serve.
                assert await asyncio.wait_for(asyncio.to_thread(lambda: "free"), timeout=2) == "free"
                assert len(started) == safe_fetch.LOOKUP_THREADS
        finally:
            release.set()
        results = await asyncio.gather(*fetches, return_exceptions=True)
        assert all(isinstance(result, safe_fetch.UnsafeUrlError | safe_fetch.FetchTimeoutError) for result in results)

    @pytest.mark.asyncio
    async def test_a_lookup_has_a_time_limit_of_its_own(self, dns):
        release = threading.Event()

        def stuck(host):
            release.wait(10)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, 0))]

        dns.answers("slow.example", stuck)
        try:
            started = time.monotonic()
            with pytest.raises(safe_fetch.UnresolvableHostError):
                await safe_fetch.check_url("https://slow.example/", lookup_timeout=0.2)
            assert time.monotonic() - started < 5
        finally:
            release.set()


class TestManyAddresses:
    """A DNS answer sent over TCP can carry thousands of addresses, all of them public."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("through", ["fetch", "a caller's client"])
    @pytest.mark.usefixtures("gc_paused")
    async def test_a_name_with_thousands_of_addresses_is_refused_at_no_cost_to_the_loop(self, dns, through):
        """Collecting 8,000 addresses took 6 s, and the event loop judged and ordered every one: now there are too many."""
        answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0)) for address in public_addresses(8000)]
        dns.answers("many.example", lambda host: answer)

        with network(lambda request: ok()) as net:
            started = time.thread_time()  # the event loop's thread
            with pytest.raises(safe_fetch.UnsafeUrlError, match="more addresses than are checked") as refused:
                if through == "fetch":
                    await safe_fetch.fetch("https://many.example/")
                else:
                    async with httpx.AsyncClient(transport=safe_fetch.PinnedTransport()) as client:
                        await client.get("https://many.example/")
            spent = time.thread_time() - started

        assert type(refused.value) is safe_fetch.UnsafeUrlError  # a refusal, not a name that did not resolve
        assert net.requests == []
        assert spent < 0.05

    @pytest.mark.asyncio
    async def test_as_many_addresses_as_are_checked_are_fetched_from(self, dns):
        addresses = public_addresses(url_validation.MAX_HOST_ADDRESSES - 1)
        dns.answers("many.example", [PUBLIC_V6, *addresses, addresses[0]])  # that many, one of them twice

        with network(lambda request: ok()) as net:
            await safe_fetch.fetch("https://many.example/")

        assert net.addresses == [addresses[0]]  # the first IPv4 address the resolver gave

    @pytest.mark.usefixtures("gc_paused")
    def test_the_addresses_to_connect_to_are_ordered_in_linear_time(self):
        """_connection_order runs on the event loop, for every hop."""
        v4 = [ipaddress.ip_address(address) for address in public_addresses(3000)]
        mapped = [ipaddress.ip_address(f"::ffff:{address}") for address in v4]  # the same, as IPv4-mapped IPv6
        v6 = [ipaddress.ip_address(f"2606:4700::{i:x}") for i in range(3000)]

        started = time.thread_time()
        order = safe_fetch._connection_order(tuple(v6 + mapped + v4))
        spent = time.thread_time() - started

        assert order == v4[: safe_fetch.MAX_CONNECT_ATTEMPTS]  # IPv4 first, each once, in the resolver's order
        assert spent < 0.25  # de-duplicating by list membership took seconds


class TestLookupPools:
    def test_a_pool_needs_a_thread(self):
        with pytest.raises(ValueError):
            safe_fetch.LookupPool(0, "no-threads-dns")

    @pytest.mark.asyncio
    async def test_names_are_looked_up_on_the_threads_of_the_pool_given(self, dns):
        dns.answers("shop.example", [PUBLIC])
        mine = safe_fetch.LookupPool(1, "my-own-dns")

        with network(lambda request: ok()):
            await safe_fetch.fetch("https://shop.example/", lookups=mine)
            await safe_fetch.fetch_json("https://shop.example/", lookups=mine)
            await safe_fetch.check_url("https://shop.example/", lookups=mine)
            async with httpx.AsyncClient(transport=safe_fetch.PinnedTransport(lookups=mine)) as client:
                await client.get("https://shop.example/")

        assert len(dns.threads) == 4
        assert all(thread.startswith("my-own-dns") for thread in dns.threads), dns.threads

    @pytest.mark.asyncio
    async def test_lookups_stuck_in_one_pool_leave_the_shared_pool_free(self, dns):
        """
        A lookup that never gets an answer holds its thread after the fetch gave up on it.
        Names a stranger chooses, looked up on a pool of the stranger's own, hold that
        pool's threads and no others: the shared pool still serves everyone else.
        """
        release = threading.Event()
        started = []

        def stuck(host):
            started.append(host)
            release.wait(10)
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

        dns.answers("slow.example", stuck)
        dns.answers("good.example", [PUBLIC])
        strangers = safe_fetch.LookupPool(2, "strangers-dns")
        try:
            with network(lambda request: ok()) as net:
                stuck_fetches = [
                    asyncio.create_task(safe_fetch.fetch("https://slow.example/", deadline=3, lookups=strangers))
                    for _ in range(safe_fetch.LOOKUP_THREADS + strangers.threads)  # enough to fill both pools
                ]
                async with asyncio.timeout(5):
                    while len(started) < strangers.threads:
                        await asyncio.sleep(0.01)
                await asyncio.sleep(0.1)  # time for more lookups to start, were there threads for them
                result = await safe_fetch.fetch("https://good.example/", deadline=2)
                stuck_threads = len(started)
        finally:
            release.set()
        await asyncio.gather(*stuck_fetches, return_exceptions=True)

        assert result.status_code == 200
        assert net.addresses == [PUBLIC]
        assert stuck_threads == strangers.threads


# ═════════════════════════════════════════════════════════════════════════════
# One spelling of the host
# ═════════════════════════════════════════════════════════════════════════════


class TestHostSpelling:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("url", "spelling"),
        [
            ("https://m\u00fcnchen-shop.de/products.json", "xn--mnchen-shop-thb.de"),
            ("https://M\u00dcNCHEN-Shop.DE/products.json", "xn--mnchen-shop-thb.de"),
            ("https://fa\u00df.example/products.json", "xn--fa-hia.example"),  # IDNA 2008, not "fass"
            ("https://\u65e5\u672c.example/products.json", "xn--wgv71a.example"),
        ],
    )
    async def test_an_internationalised_name_is_converted_once_and_used_everywhere(self, dns, url, spelling):
        dns.answers(spelling, [PUBLIC])

        with network(lambda request: ok()) as net:
            result = await safe_fetch.fetch(url)

        assert result.status_code == 200
        assert dns.lookups == [spelling]
        assert net.urls == [f"https://{spelling}/products.json"]
        assert net.requests[0].extensions["sni_hostname"] == spelling
        assert result.url == f"https://{spelling}/products.json"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "https://\uff53hop.example/",  # full-width "s": the idna package refuses it
            "https://sho\u200bp.example/",
            "https://a b.example/",
            "https://a%20b.example/",
            "https://a..b.example/",
            "https://" + "a" * 64 + ".example/",
            "http://127.0.0.1[v1.x].attacker.example/",  # urllib and httpx read different hosts here
            f"http://a[v1.x]{LONG_LABEL}.example/",  # ... and the one httpx reads is too long to be a name
            f"https://{LONG_LABEL}.example/",
            "https://xn--ls8h.example/",  # httpx cannot decode it (U+1F4A9 is no IDNA 2008 name), so cannot request it
            "ftp://shop.example/",
            "https://",
            "https://[",
        ],
    )
    async def test_a_url_without_one_clear_host_is_refused_before_any_lookup(self, dns, url):
        with network(lambda request: ok()) as net:
            with pytest.raises(safe_fetch.UnsafeUrlError) as refused:
                await safe_fetch.fetch(url)

        assert dns.lookups == []
        assert net.requests == []
        assert refused.value.category == "unsafe_url"

    @pytest.mark.asyncio
    async def test_check_url_does_everything_but_send(self, dns):
        dns.answers("xn--mnchen-shop-thb.de", [PUBLIC, PUBLIC_V6])

        with network(lambda request: ok()) as net:
            checked = await safe_fetch.check_url("https://m\u00fcnchen-shop.de:8443/hook?x=1#top")

        assert checked == safe_fetch.CheckedUrl(
            url="https://xn--mnchen-shop-thb.de:8443/hook?x=1",
            host="xn--mnchen-shop-thb.de",
            addresses=(ipaddress.ip_address(PUBLIC), ipaddress.ip_address(PUBLIC_V6)),
        )
        assert net.requests == []

    @pytest.mark.asyncio
    async def test_a_redirect_to_an_internationalised_name_is_converted_the_same_way(self, dns):
        """Every hop is built as the first one is (the URL a redirect gives included): one spelling, everywhere."""
        dns.answers("shop.example", [PUBLIC])
        dns.answers("xn--fa-hia.example", [PUBLIC])

        with network(in_turn(redirect("http://fa\u00df.example/x"), ok())) as net:
            result = await safe_fetch.fetch("https://shop.example/")

        assert result.url == "http://xn--fa-hia.example/x"
        assert net.urls == ["https://shop.example/", "http://xn--fa-hia.example/x"]
        assert dns.lookups == ["shop.example", "xn--fa-hia.example"]


class TestRedirectLocations:
    """
    httpx reads the Location of every 301/302/303/307/308 answer, followed or not, and
    hands the host it names to the idna package, which converts (or decodes) a label in
    time quadratic in its length, on the event loop: a store answering 302 to 5,000
    different CJK characters held the loop for 17 s through the prospect audit (idna 3.11,
    the release requirements-lock.txt pins; newer releases bound it). PinnedTransport
    checks the Location before httpx sees it.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "location",
        [
            f"http://{LONG_LABEL}.example/products.json",
            f"//{LONG_LABEL}.example/products.json",  # scheme-relative
            f"https://user:pw@{LONG_LABEL}.example:8443/x",  # the host after the "@", before the port
            "http://xn--" + "a" * 5000 + ".example/",  # an ASCII label httpx would decode
            "http://" + ("a" * 63 + ".") * 4 + "example/",  # 263 characters in labels of 63
            "https://shop.example/" + "x" * safe_fetch.MAX_LOCATION_LENGTH,  # a Location too long
        ],
    )
    @pytest.mark.parametrize("method", ["GET", "POST"])  # a POST's redirect is not followed, but httpx reads it
    @pytest.mark.usefixtures("gc_paused")
    async def test_a_location_httpx_should_not_read_is_refused_before_it_does(self, dns, location, method):
        dns.answers("shop.example", [PUBLIC])
        body = {"content": b"{}"} if method == "POST" else {}

        with network(lambda request: redirect(location)) as net, idna_inputs() as converted:
            started = time.thread_time()
            with pytest.raises(safe_fetch.ResponseRefusedError, match="redirect to a URL that is not followed"):
                await safe_fetch.fetch("https://shop.example/products.json", method=method, **body)
            spent = time.thread_time() - started

        assert len(net.requests) == 1
        assert all(len(name) <= 254 for name in converted)
        assert spent < 0.5

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", sorted(safe_fetch.REDIRECT_STATUSES))
    async def test_the_location_of_every_redirect_status_is_checked(self, dns, status_code):
        dns.answers("shop.example", [PUBLIC])

        with (
            network(lambda request: redirect(f"http://{LONG_LABEL}.example/", status_code)),
            idna_inputs() as converted,
        ):
            with pytest.raises(safe_fetch.ResponseRefusedError, match="not followed"):
                await safe_fetch.fetch("https://shop.example/")

        assert all(len(name) <= 254 for name in converted)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "location",
        [
            "https://xn--ls8h.example/products.json",  # U+1F4A9: no host name in IDNA 2008, so httpx's decoding raises
            "//xn--zzzz.example/x",  # not Punycode at all
            "http://shop.example:abc/",  # a port that is not a number
        ],
    )
    async def test_a_location_httpx_cannot_read_or_decode_is_refused_as_such(self, dns, location):
        """httpx would raise on these: an error of the idna package, which is not an httpx error, or its own."""
        dns.answers("shop.example", [PUBLIC])

        with network(in_turn(redirect(location), ok())) as net:
            with pytest.raises(safe_fetch.ResponseRefusedError, match="not followed"):
                await safe_fetch.fetch_json("https://shop.example/products.json")

        assert len(net.requests) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("location", ["http://[::1%25é]/", "http://[2606:4700::1%25一]:8443/x"])
    @pytest.mark.parametrize("through", ["fetch", "a caller's client", "a caller's client following redirects"])
    async def test_a_location_httpx_cannot_encode_is_refused_and_closed(self, dns, location, through):
        """
        An IPv6 literal whose zone is not ASCII: httpx reads the Location and decodes its
        host, then raises a bare UnicodeEncodeError as it builds the redirect's Host header,
        followed or not. Out of a caller's own client that is neither a SafeFetchError nor an
        httpx error (a caller that catches httpx errors answered 500); fetch() made it a
        FetchFailedError. It is refused like any Location httpx cannot handle.
        """
        dns.answers("store.example", [PUBLIC])
        closed = []

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"moved"

            async def aclose(self):
                closed.append(True)

        def moved(request):
            return httpx.Response(302, headers=[(b"Location", location.encode())], stream=Body())

        with network(moved) as net:
            with pytest.raises(safe_fetch.ResponseRefusedError, match="redirect to a URL that is not followed"):
                if through == "fetch":
                    await safe_fetch.fetch("https://store.example/products.json")
                else:
                    async with httpx.AsyncClient(
                        transport=safe_fetch.PinnedTransport(), follow_redirects=through.endswith("redirects")
                    ) as client:
                        await client.get("https://store.example/products.json")

        assert len(net.requests) == 1
        assert closed == [True]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("location", ["http:127.0.0.1/", "http:\\\\127.0.0.1\\", "https:shop.example"])
    @pytest.mark.parametrize("through", ["fetch", "a caller's client", "a caller's client following redirects"])
    async def test_a_location_with_a_scheme_and_no_host_that_httpx_cannot_complete_is_refused(
        self, dns, location, through
    ):
        """
        httpx completes a Location with a scheme and no host with the requested host, and
        raises InvalidURL, followed or not, where that makes no URL (a path that does not
        begin with "/"). Out of a caller's own client that was a bare InvalidURL; fetch()
        took it for a failed connection, which a caller retries. Refused, once, like any
        Location httpx cannot handle; nothing is sent anywhere else.
        """
        dns.answers("shop.example", [PUBLIC])

        with network(in_turn(redirect(location), ok())) as net:
            with pytest.raises(safe_fetch.ResponseRefusedError, match="redirect to a URL that is not followed"):
                if through == "fetch":
                    await safe_fetch.fetch("https://shop.example/products.json")
                else:
                    async with httpx.AsyncClient(
                        transport=safe_fetch.PinnedTransport(), follow_redirects=through.endswith("redirects")
                    ) as client:
                        await client.get("https://shop.example/products.json")

        assert net.addresses == [PUBLIC]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("as_json", [False, True])
    async def test_a_location_with_a_scheme_and_a_path_only_is_followed_on_the_requested_host(self, dns, as_json):
        """httpx and urljoin() both complete "https:/next" with the requested host, as browsers do."""
        dns.answers("shop.example", [PUBLIC])

        with network(in_turn(redirect("https:/next"), ok())) as net:
            await (safe_fetch.fetch_json if as_json else safe_fetch.fetch)("https://shop.example/products.json")

        assert [request.url.path for request in net.requests] == ["/products.json", "/next"]
        assert [request.headers["host"] for request in net.requests] == ["shop.example", "shop.example"]
        assert net.addresses == [PUBLIC, PUBLIC]

    @pytest.mark.asyncio
    async def test_a_refused_redirect_is_closed_before_it_is_refused(self, dns):
        """Left open, it would keep a connection of a caller's long-lived client busy for nothing."""
        dns.answers("shop.example", [PUBLIC])
        closed = []

        class Body(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"moved"

            async def aclose(self):
                closed.append(True)

        location = f"https://{LONG_LABEL}.example/".encode()
        with network(lambda request: httpx.Response(302, headers=[(b"Location", location)], stream=Body())):
            with pytest.raises(safe_fetch.ResponseRefusedError, match="not followed"):
                await safe_fetch.fetch("https://shop.example/")

        assert closed == [True]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "location",
        [
            "http://a]b/",  # a bracket without its pair
            "http://u\uff03@shop.example/",  # a full-width "#" in the user name, "#" under NFKC
        ],
    )
    @pytest.mark.parametrize("as_json", [False, True])
    async def test_a_location_httpx_reads_and_urllib_refuses_is_refused_as_malformed(self, dns, location, as_json):
        """urljoin() raises ValueError for these: the remote's doing, so a SafeFetchError and not a caller's ValueError."""
        dns.answers("shop.example", [PUBLIC])

        with network(in_turn(redirect(location), ok())) as net:
            with pytest.raises(safe_fetch.UnsafeUrlError, match="the URL is malformed"):
                await (safe_fetch.fetch_json if as_json else safe_fetch.fetch)("https://shop.example/products.json")

        assert len(net.requests) == 1

    @pytest.mark.asyncio
    async def test_a_redirect_from_a_host_httpx_cannot_decode_is_refused_as_such(self, dns):
        """
        To compare origins on a redirect, httpx decodes the requested host as well. fetch()
        never requests such a host (see TestHostSpelling), but a caller's client that sets
        its own Host header can: "xn--ls8h" would make httpx raise.
        """
        dns.answers("xn--ls8h.example", [PUBLIC])

        with network(in_turn(redirect("/next"), ok())) as net:
            async with httpx.AsyncClient(transport=safe_fetch.PinnedTransport()) as client:
                with pytest.raises(safe_fetch.ResponseRefusedError, match="not followed"):
                    await client.get("https://xn--ls8h.example/", headers={"Host": "xn--ls8h.example"})

        assert len(net.requests) == 1

    @pytest.mark.asyncio
    async def test_long_but_ordinary_locations_are_followed(self, dns):
        long_query = "https://www.shop.example/en/products.json?ref=" + "x" * 7000  # within MAX_LOCATION_LENGTH
        idn = "http://" + UE + "a" * 50 + ".example/products.json"  # a label of 51 characters, 58 as ASCII
        idn_spelling = idna.encode(UE + "a" * 50 + ".example").decode("ascii")
        dns.answers("shop.example", [PUBLIC])
        dns.answers("www.shop.example", [PUBLIC])
        dns.answers(idn_spelling, [PUBLIC])

        with network(in_turn(redirect(long_query), redirect(idn), ok())) as net:
            assert await safe_fetch.fetch_json("https://shop.example/products.json") == ONE_PRODUCT

        assert net.urls == ["https://shop.example/products.json", long_query, f"http://{idn_spelling}/products.json"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("follow_redirects", [False, True])
    async def test_a_callers_own_client_gets_the_refusal_too(self, dns, follow_redirects):
        dns.answers("store.example", [PUBLIC])

        with network(in_turn(redirect(f"https://{LONG_LABEL}.example/"), ok())) as net, idna_inputs() as converted:
            async with httpx.AsyncClient(
                transport=safe_fetch.PinnedTransport(), follow_redirects=follow_redirects
            ) as client:
                with pytest.raises(safe_fetch.ResponseRefusedError):
                    await client.get("https://store.example/wp-json/wc/v3/products")

        assert len(net.requests) == 1
        assert converted == []


class TestUrlsThatAreNotAscii:
    """
    urllib (urljoin, urlsplit) normalises every host part it parses that is not ASCII
    (NFKC), and NFKC puts a run of combining marks in order with an insertion sort, in time
    quadratic in the run: a store answering 302 with Locations whose userinfo was 8,160
    marks that stand for two each held the event loop 6 to 7 s per request through the
    prospect audit, three parses per redirect. A Location may hold
    MAX_NON_ASCII_IN_LOCATION characters that are not ASCII and a URL that is requested
    MAX_NON_ASCII_IN_URL, counted over the whole string before urllib sees it.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "location",
        [
            "https://a{marks}@shop.example/next",  # in the userinfo
            "//a{marks}@shop.example/next",  # protocol-relative
            " //a{marks}@shop.example/next",  # urllib strips the space and reads a host part; httpx reads a path
            "https://shop.example/next/{marks}",  # where urllib does not normalise: counted all the same
        ],
    )
    @pytest.mark.parametrize("as_json", [False, True])
    @pytest.mark.usefixtures("gc_paused")
    async def test_a_location_with_more_than_any_server_sends_is_refused_before_urllib_parses_it(
        self, dns, location, as_json
    ):
        dns.answers("shop.example", [PUBLIC])
        room = safe_fetch.MAX_LOCATION_LENGTH - len(location.format(marks=""))
        hostile = location.format(marks=costly_marks(room))  # within MAX_LOCATION_LENGTH
        # The relative Locations after it would keep its userinfo.
        answers = in_turn(redirect(hostile), redirect("/third"), redirect("?page=2"), ok())

        with network(answers) as net, nfkc_inputs() as normalised:
            started = time.thread_time()  # the event loop's thread
            with pytest.raises(safe_fetch.ResponseRefusedError, match="redirect to a URL that is not followed"):
                await (safe_fetch.fetch_json if as_json else safe_fetch.fetch)("https://shop.example/products.json")
            spent = time.thread_time() - started

        assert len(net.requests) == 1
        assert normalised == []  # urllib never parsed it
        assert spent < 0.2  # 6 to 7 s before

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("gc_paused")
    async def test_a_location_at_the_bound_is_followed_at_little_cost(self, dns):
        """As many of the costliest characters as a Location may hold, kept by the relative Locations after it."""
        dns.answers("shop.example", [PUBLIC])
        userinfo = "a" + costly_marks(safe_fetch.MAX_NON_ASCII_IN_LOCATION)
        answers = in_turn(
            redirect(f"https://{userinfo}@shop.example/second"), redirect("/third"), redirect("?page=2"), ok()
        )

        with network(answers) as net:
            started = time.thread_time()
            assert await safe_fetch.fetch_json("https://shop.example/first") == ONE_PRODUCT
            spent = time.thread_time() - started

        assert len(net.requests) == 4
        assert net.urls[1:] == [
            "https://shop.example/second",
            "https://shop.example/third",
            "https://shop.example/third?page=2",
        ]
        assert ["authorization" in request.headers for request in net.requests] == [False, True, True, True]
        assert spent < 0.2

    @pytest.mark.asyncio
    async def test_one_character_more_is_refused(self, dns):
        dns.answers("shop.example", [PUBLIC])
        userinfo = "a" + costly_marks(safe_fetch.MAX_NON_ASCII_IN_LOCATION + 1)

        with network(in_turn(redirect(f"https://{userinfo}@shop.example/second"), ok())) as net:
            with pytest.raises(safe_fetch.ResponseRefusedError, match="not followed"):
                await safe_fetch.fetch("https://shop.example/first")

        assert len(net.requests) == 1

    @pytest.mark.asyncio
    async def test_locations_with_a_few_characters_that_are_not_ascii_are_followed(self, dns):
        dns.answers("shop.example", [PUBLIC])
        dns.answers("xn--mnchen-shop-thb.de", [PUBLIC])
        answers = in_turn(
            redirect(f"https://m{UE}nchen-shop.de/produkte/größe?q={UE}"),  # an IDN host, a Unicode path
            redirect("/日本語/商品"),  # a relative Location in Japanese
            redirect("https://shop.example/" + "é" * safe_fetch.MAX_NON_ASCII_IN_LOCATION),  # at the bound
            ok(),
        )

        with network(answers) as net:
            assert await safe_fetch.fetch_json("https://shop.example/products.json") == ONE_PRODUCT

        assert net.urls == [
            "https://shop.example/products.json",
            "https://xn--mnchen-shop-thb.de/produkte/gr%C3%B6%C3%9Fe?q=%C3%BC",
            "https://xn--mnchen-shop-thb.de/%E6%97%A5%E6%9C%AC%E8%AA%9E/%E5%95%86%E5%93%81",
            "https://shop.example/" + "%C3%A9" * safe_fetch.MAX_NON_ASCII_IN_LOCATION,
        ]

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("gc_paused")
    async def test_a_url_with_more_than_any_url_holds_is_refused_before_anything_parses_it(self, dns):
        """16,000 of the costliest characters: urlsplit alone took 3 s over this one."""
        dns.answers("hooks.example", [PUBLIC])
        url = f"https://a{costly_marks(16_000)}@hooks.example/x"

        with network(lambda request: ok()) as net, nfkc_inputs() as normalised:
            started = time.thread_time()
            with pytest.raises(safe_fetch.UnsafeUrlError, match="the URL is malformed"):
                await safe_fetch.check_url(url)
            checked = time.thread_time() - started
            with pytest.raises(safe_fetch.UnsafeUrlError, match="the URL is malformed"):
                await safe_fetch.fetch(url)
            spent = time.thread_time() - started

        assert checked < 0.1
        assert spent < 0.1
        assert normalised == []
        assert dns.lookups == []
        assert net.requests == []

    @pytest.mark.asyncio
    async def test_a_url_at_the_bound_is_fetched_and_one_character_more_is_refused(self, dns):
        """A merchant's page with a long non-Latin path fits several times over."""
        dns.answers("shop.example", [PUBLIC])
        path = ("商品カテゴリ" * 200)[: safe_fetch.MAX_NON_ASCII_IN_URL]

        with network(lambda request: ok()) as net:
            result = await safe_fetch.fetch(f"https://shop.example/{path}")
            with pytest.raises(safe_fetch.UnsafeUrlError, match="the URL is malformed"):
                await safe_fetch.fetch(f"https://shop.example/{path}商")
            with pytest.raises(safe_fetch.UnsafeUrlError, match="the URL is malformed"):
                await safe_fetch.check_url(f"https://shop.example/{path}商")

        assert result.status_code == 200
        assert len(net.requests) == 1
        assert dns.lookups == ["shop.example"]

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("gc_paused")
    async def test_a_url_at_the_bound_of_the_costliest_characters_is_checked_at_little_cost(self, dns):
        dns.answers("hooks.example", [PUBLIC])
        url = f"https://a{costly_marks(safe_fetch.MAX_NON_ASCII_IN_URL)}@hooks.example/x"

        started = time.thread_time()
        checked = await safe_fetch.check_url(url)
        spent = time.thread_time() - started

        assert checked.host == "hooks.example"
        assert spent < 0.1  # about 12 ms: one parse by urllib

    def test_the_bounds_are_the_ones_whose_cost_was_measured(self):
        """
        The tests above take the bounds as they are. These are the values whose cost was
        measured (a parse at most 12 ms for a URL, under a millisecond for a Location) and
        that leave room for a merchant's non-Latin URL: a change needs a new measurement.
        """
        assert safe_fetch.MAX_NON_ASCII_IN_LOCATION == 256
        assert safe_fetch.MAX_NON_ASCII_IN_URL == url_validation.MAX_NON_ASCII_IN_URL == 1024


class TestCookies:
    """
    An httpx client hands every answer it gets to its cookie jar, on the event loop:
    redirects, errors, answers to a POST. http.cookiejar parses a Set-Cookie2 header that
    comes with a Set-Cookie one in time quadratic in its length: three answers with a
    96 KB one held the loop for 8 s through the prospect audit, and the fetch succeeded.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("as_json", [False, True])
    @pytest.mark.usefixtures("gc_paused")
    async def test_cookies_a_remote_sets_are_neither_parsed_nor_sent_back(self, dns, as_json):
        dns.answers("shop.example", [PUBLIC])
        answers = in_turn(setting_cookies(302, "/second"), setting_cookies(302, "/third"), setting_cookies(200))

        with network(answers) as net, cookie_parsing() as parsed:
            started = time.thread_time()  # the event loop's thread
            if as_json:
                assert await safe_fetch.fetch_json("https://shop.example/first") == ONE_PRODUCT
            else:
                result = await safe_fetch.fetch("https://shop.example/first")
            spent = time.thread_time() - started

        assert parsed == []  # nothing reached http.cookiejar's parsers
        assert [request.headers.get("cookie") for request in net.requests] == [None, None, None]  # nor was sent back
        assert spent < 0.5
        if not as_json:
            assert json.loads(result.content) == ONE_PRODUCT
            assert result.headers.get_list("set-cookie") == ["session=remote; Path=/"]
            assert "set-cookie2" not in result.headers

    @pytest.mark.asyncio
    async def test_the_callers_own_cookie_header_is_still_sent(self, dns):
        dns.answers("shop.example", [PUBLIC])

        with network(in_turn(setting_cookies(302, "/second"), ok())) as net:
            await safe_fetch.fetch("https://shop.example/first", headers={"Cookie": "consent=yes"})

        assert [request.headers.get("cookie") for request in net.requests] == ["consent=yes", "consent=yes"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("follow_redirects", [False, True])
    @pytest.mark.usefixtures("gc_paused")
    async def test_no_answer_leaves_the_transport_with_a_set_cookie2_header(self, dns, follow_redirects):
        """A caller's own client keeps httpx's cookie jar: Set-Cookie still works, Set-Cookie2 never reaches it."""
        dns.answers("store.example", [PUBLIC])

        with network(in_turn(setting_cookies(302, "/next"), setting_cookies(200))) as net, cookie_parsing() as parsed:
            async with httpx.AsyncClient(
                transport=safe_fetch.PinnedTransport(), follow_redirects=follow_redirects
            ) as client:
                started = time.thread_time()
                response = await client.get("https://store.example/start")
                spent = time.thread_time() - started

        assert "set-cookie2" not in response.headers
        assert response.headers.get_list("set-cookie") == ["session=remote; Path=/"]
        assert client.cookies["session"] == "remote"
        assert ("Set-Cookie", ["session=remote; Path=/"]) in parsed  # the jar did its work ...
        set_cookie2_parsed = [values for kind, values in parsed if kind == "Set-Cookie2"]
        assert set_cookie2_parsed == [[]] * len(net.requests)  # ... and was handed no Set-Cookie2
        assert spent < 0.5
        if follow_redirects:
            assert net.requests[1].headers["cookie"] == "session=remote"  # the client's own business

    @pytest.mark.asyncio
    async def test_a_callers_own_client_given_ignored_cookies_keeps_none(self, dns):
        dns.answers("store.example", [PUBLIC])

        with network(in_turn(setting_cookies(200), ok())) as net, cookie_parsing() as parsed:
            async with httpx.AsyncClient(
                transport=safe_fetch.PinnedTransport(), cookies=safe_fetch.IgnoredCookies()
            ) as client:
                await client.get("https://store.example/one")
                await client.get("https://store.example/two")

        assert len(client.cookies) == 0
        assert "cookie" not in net.requests[1].headers
        assert parsed == []

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("gc_paused")
    async def test_a_head_of_thousands_of_set_cookie2_fields_is_cleaned_in_linear_time(self, dns):
        """
        httpx deletes the fields of a name one list index at a time, each deletion moving
        every field after it: with 6,000 Set-Cookie2 fields ahead of 20,000 others a request
        cost 0.14 s of loop CPU, against 0.04 s with the same fields the other way round.
        They are left out in one pass now, wherever they stand.
        """
        dns.answers("store.example", [PUBLIC])
        set_cookie2 = [(b"Set-Cookie2", b"c%d=1" % i) for i in range(6_000)]
        others = [(b"X-Field-%d" % i, b"v") for i in range(20_000)]
        heads = {"/ahead": set_cookie2 + others, "/behind": others + set_cookie2}
        spent: dict[str, list[float]] = {path: [] for path in heads}

        with network(lambda request: httpx.Response(200, headers=heads[request.url.path])):
            async with httpx.AsyncClient(
                transport=safe_fetch.PinnedTransport(), cookies=safe_fetch.IgnoredCookies()
            ) as client:
                for _ in range(3):
                    for path in heads:
                        started = time.thread_time()
                        response = await client.get(f"https://store.example{path}")
                        spent[path].append(time.thread_time() - started)
                        assert response.headers.raw == others  # no Set-Cookie2 left, every other field in order

        assert min(spent["/ahead"]) < 2 * min(spent["/behind"]), spent


# ═════════════════════════════════════════════════════════════════════════════
# What callers can ask for
# ═════════════════════════════════════════════════════════════════════════════


class TestPostAndHeaders:
    @pytest.mark.asyncio
    async def test_an_ordinary_merchant_webhook_is_posted(self, dns):
        dns.answers("hooks.merchant.example", [PUBLIC])
        payload = json.dumps({"event": "alert"}).encode()
        headers = {"Content-Type": "application/json", "X-SSP-Signature": "sha256=abc", "X-SSP-Timestamp": "1"}

        with network(lambda request: httpx.Response(204)) as net:
            result = await safe_fetch.fetch(
                "https://hooks.merchant.example/alerts",
                method="POST",
                content=payload,
                headers=headers,
                user_agent="SSP-Webhook/1.0",
            )

        assert result.status_code == 204
        assert result.content == b""
        assert net.bodies == [payload]
        request = net.requests[0]
        assert request.method == "POST"
        assert (request.headers["content-type"], request.headers["x-ssp-signature"]) == (
            "application/json",
            "sha256=abc",
        )
        assert request.headers["user-agent"] == "SSP-Webhook/1.0"

    @pytest.mark.asyncio
    async def test_a_slack_webhook_is_posted_and_other_hosts_are_not(self, dns):
        dns.answers("hooks.slack.com", [PUBLIC])
        slack = {"allowed_hosts": {"hooks.slack.com"}, "method": "POST", "content": b"{}"}

        with network(lambda request: httpx.Response(200, text="ok")) as net:
            result = await safe_fetch.fetch("https://hooks.slack.com/services/T0/B0/x", **slack)
            for elsewhere in (
                "https://hooks.slack.com.attacker.example/x",
                "https://slack.com/x",
                "https://x.hooks.slack.com/x",  # exact names: not their subdomains
                "https://evil-hooks.slack.com/x",
                f"https://{PUBLIC}/",
            ):
                with pytest.raises(safe_fetch.UnsafeUrlError, match="not one these requests may go to"):
                    await safe_fetch.fetch(elsewhere, **slack)

        assert result.status_code == 200
        assert net.urls == ["https://hooks.slack.com/services/T0/B0/x"]
        assert dns.lookups == ["hooks.slack.com"]

    @pytest.mark.asyncio
    async def test_a_redirect_off_the_allowed_hosts_is_not_followed(self, dns):
        dns.answers("hooks.slack.com", [PUBLIC])

        with network(in_turn(redirect(f"https://{OTHER_PUBLIC}/"), ok())) as net:
            with pytest.raises(safe_fetch.UnsafeUrlError):
                await safe_fetch.fetch("https://hooks.slack.com/x", allowed_hosts=["hooks.slack.com"])

        assert len(net.requests) == 1

    @pytest.mark.asyncio
    async def test_check_url_keeps_to_the_allowed_hosts_too(self, dns):
        dns.answers("x.example", [PUBLIC])
        dns.answers("hooks.slack.com", [PUBLIC])

        with pytest.raises(safe_fetch.UnsafeUrlError, match="not one these requests may go to"):
            await safe_fetch.check_url("https://x.example/", allowed_hosts={"hooks.slack.com"})
        assert dns.lookups == []  # refused before any lookup
        checked = await safe_fetch.check_url("https://HOOKS.slack.com/services/x", allowed_hosts={"hooks.slack.com"})

        assert checked.host == "hooks.slack.com"
        assert dns.lookups == ["hooks.slack.com"]

    @pytest.mark.asyncio
    async def test_a_post_is_never_redirected(self, dns):
        dns.answers("hooks.merchant.example", [PUBLIC])

        with network(in_turn(redirect(f"https://{OTHER_PUBLIC}/"), ok())) as net:
            result = await safe_fetch.fetch("https://hooks.merchant.example/x", method="POST", content=b"{}")
            with pytest.raises(ValueError):
                await safe_fetch.fetch(
                    "https://hooks.merchant.example/x", method="POST", content=b"{}", max_redirects=1
                )

        assert result.status_code == 302
        assert len(net.requests) == 1  # the refused call sent nothing

    @pytest.mark.asyncio
    async def test_credentials_in_the_url_go_to_its_origin_only(self, dns):
        """A webhook URL may carry Basic credentials ("https://user:password@host/"): they are kept, and stay with the host."""
        dns.answers("hooks.merchant.example", [PUBLIC])
        dns.answers("elsewhere.example", [PUBLIC])

        assert safe_fetch._hop("https://u:p@hooks.merchant.example/x").url == "https://u:p@hooks.merchant.example/x"
        with network(in_turn(redirect("/next"), redirect("https://elsewhere.example/"), ok())) as net:
            await safe_fetch.fetch("https://u:p@hooks.merchant.example/x")

        assert [request.headers.get("authorization") for request in net.requests] == ["Basic dTpw", "Basic dTpw", None]
        assert [request.headers["host"] for request in net.requests] == [
            "hooks.merchant.example",
            "hooks.merchant.example",
            "elsewhere.example",
        ]

    @pytest.mark.asyncio
    async def test_caller_headers_stay_with_the_callers_origin(self, dns):
        dns.answers("shop.example", [PUBLIC])
        dns.answers("www.shop.example", [PUBLIC])
        headers = {"Accept": "text/html", "Cookie": "session=caller", "Accept-Language": "de"}
        answers = in_turn(
            redirect("/same-origin"),
            redirect("https://www.shop.example/other-host"),
            ok(),
        )

        with network(answers) as net:
            await safe_fetch.fetch("https://shop.example/", headers=headers, user_agent="Test/1.0")

        first, same_origin, other_origin = net.requests
        for request in (first, same_origin):
            assert (request.headers["cookie"], request.headers["accept-language"]) == ("session=caller", "de")
        assert "cookie" not in other_origin.headers
        assert "accept-language" not in other_origin.headers
        assert other_origin.headers["accept"] == "*/*"
        # The fetch's own headers go with every hop.
        assert [request.headers["user-agent"] for request in net.requests] == ["Test/1.0"] * 3
        assert [request.headers["accept-encoding"] for request in net.requests] == ["identity"] * 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "redirect_to",
        ["http://shop.example/x", "https://shop.example:8443/x"],  # another scheme or port is another origin
    )
    async def test_another_scheme_or_port_is_another_origin(self, dns, redirect_to):
        dns.answers("shop.example", [PUBLIC])

        with network(in_turn(redirect(redirect_to), ok())) as net:
            await safe_fetch.fetch("https://shop.example/", headers={"Cookie": "a=1"})

        assert ["cookie" in request.headers for request in net.requests] == [True, False]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "headers",
        [
            {"Authorization": "Bearer x"},
            {"Host": "internal.example"},
            {"Transfer-Encoding": "chunked"},
            {"Content-Length": "5"},
            {"Accept-Encoding": "gzip"},
            {"User-Agent": "set it with user_agent="},
            {"X-Forwarded-For": "127.0.0.1"},
            {"Metadata-Flavor": "Google"},
            {"Accept": "text/html\r\nX-Injected: 1"},
            {"Accept": "caf\u00e9"},
            {"Cookie": "a" * (safe_fetch.MAX_HEADER_VALUE_LENGTH + 1)},
        ],
    )
    async def test_headers_outside_the_allow_list_or_unsafe_values_are_refused(self, dns, headers):
        with network(lambda request: ok()) as net, pytest.raises(ValueError):
            await safe_fetch.fetch("https://shop.example/", headers=headers)

        assert net.requests == []
        assert dns.lookups == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "user_agent",
        [
            "Test/1.0\r\nX-Injected: 1",
            "café/1.0",
            "a" * (safe_fetch.MAX_HEADER_VALUE_LENGTH + 1),
        ],
    )
    async def test_a_user_agent_that_is_no_safe_header_value_is_refused(self, dns, user_agent):
        """Chosen in code, but checked as a caller's header values are, before anything is looked up or sent."""
        dns.answers("shop.example", [PUBLIC])  # the store answers: without the check, the request would go out

        with network(lambda request: ok()) as net, pytest.raises(ValueError):
            await safe_fetch.fetch("https://shop.example/", user_agent=user_agent)

        assert net.requests == []
        assert dns.lookups == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("arguments", "error"),
        [
            ({"method": "PUT", "content": b"{}"}, ValueError),
            ({"method": "delete"}, ValueError),
            ({"content": b"x"}, ValueError),  # a GET with a body
            ({"method": "get", "content": b"x"}, ValueError),
            ({"allowed_hosts": "hooks.slack.com"}, TypeError),  # one string, not a collection of names
        ],
    )
    async def test_arguments_a_caller_should_not_pass_are_refused_before_anything_is_looked_up(
        self, dns, arguments, error
    ):
        dns.answers("hooks.slack.com", [PUBLIC])  # the host answers: without the checks, the request would go out

        with network(lambda request: ok()) as net, pytest.raises(error):
            await safe_fetch.fetch("https://hooks.slack.com/services/x", **arguments)

        assert net.requests == []
        assert dns.lookups == []

    @pytest.mark.asyncio
    async def test_allowed_hosts_given_as_one_string_is_refused_everywhere(self, dns):
        """A string is a collection of one-letter names: taken as one, it would allow none of them, silently."""
        dns.answers("hooks.slack.com", [PUBLIC])

        with pytest.raises(TypeError):
            await safe_fetch.check_url("https://hooks.slack.com/x", allowed_hosts="hooks.slack.com")
        with pytest.raises(TypeError):
            safe_fetch.PinnedTransport(allowed_hosts="hooks.slack.com")
        assert (await safe_fetch.check_url("https://hooks.slack.com/x", allowed_hosts=["hooks.slack.com"])).host == (
            "hooks.slack.com"
        )

        assert dns.lookups == ["hooks.slack.com"]  # the last call only

    @pytest.mark.asyncio
    async def test_a_header_value_of_the_greatest_length_allowed_is_sent(self, dns):
        dns.answers("shop.example", [PUBLIC])
        value = "a=" + "b" * (safe_fetch.MAX_HEADER_VALUE_LENGTH - 2)

        with network(lambda request: ok()) as net:
            await safe_fetch.fetch("https://shop.example/", headers={"Cookie": value})

        assert net.requests[0].headers["cookie"] == value

    @pytest.mark.asyncio
    async def test_the_host_header_always_names_the_host_requested(self, dns):
        dns.answers("shop.example", [PUBLIC])

        with network(lambda request: ok()) as net:
            async with httpx.AsyncClient(transport=safe_fetch.PinnedTransport()) as client:
                await client.get("https://shop.example/", headers={"Host": "internal.example"})

        assert net.requests[0].headers["host"] == "shop.example"
        assert net.addresses == [PUBLIC]


class TestPerCallLimits:
    @pytest.mark.asyncio
    async def test_the_byte_cap_is_the_callers(self, dns):
        dns.answers("shop.example", [PUBLIC])

        with network(lambda request: httpx.Response(200, content=b"x" * 2049)):
            with pytest.raises(safe_fetch.ResponseRefusedError, match="too large"):
                await safe_fetch.fetch("https://shop.example/", max_bytes=2048)
            assert len((await safe_fetch.fetch("https://shop.example/", max_bytes=2049)).content) == 2049

    @pytest.mark.asyncio
    async def test_the_redirect_limit_is_the_callers(self, dns):
        dns.answers("shop.example", [PUBLIC])

        with network(lambda request: redirect("/again")) as net:
            with pytest.raises(safe_fetch.ResponseRefusedError, match="more than 1 redirects"):
                await safe_fetch.fetch("https://shop.example/", max_redirects=1)
            assert len(net.requests) == 2
            result = await safe_fetch.fetch("https://shop.example/", max_redirects=0)

        assert result.status_code == 302  # not followed: the answer as it came
        assert len(net.requests) == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize("as_json", [False, True])
    async def test_a_redirect_without_a_location_is_refused(self, dns, as_json):
        dns.answers("shop.example", [PUBLIC])

        with network(in_turn(httpx.Response(302), ok())) as net:
            with pytest.raises(safe_fetch.ResponseRefusedError, match="without a Location"):
                await (safe_fetch.fetch_json if as_json else safe_fetch.fetch)("https://shop.example/")

        assert len(net.requests) == 1

    @pytest.mark.asyncio
    async def test_the_deadline_is_the_callers(self, dns):
        dns.answers("shop.example", [PUBLIC])

        async def slow(request):
            await asyncio.sleep(5)
            return ok()

        with network(slow):
            started = time.monotonic()
            with pytest.raises(safe_fetch.FetchTimeoutError) as refused:
                await safe_fetch.fetch("https://shop.example/", deadline=0.2)
            assert time.monotonic() - started < 3

        assert refused.value.category == "timeout"

    def test_fetch_slots_number_at_least_one(self):
        with pytest.raises(ValueError):
            safe_fetch.FetchSlots(0)
        assert safe_fetch.FetchSlots(1).limit == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("limits", [{"deadline": None}, {"deadline": 0}, {"max_bytes": None}, {"max_bytes": 0}])
    async def test_a_fetch_without_a_deadline_or_a_byte_cap_is_refused(self, dns, limits):
        with network(lambda request: ok()) as net, pytest.raises(ValueError):
            await safe_fetch.fetch("https://shop.example/", **limits)

        assert net.requests == []

    @pytest.mark.asyncio
    async def test_a_body_is_read_only_for_a_2xx_answer(self, dns):
        dns.answers("shop.example", [PUBLIC])
        pulled = []

        async def endless():
            while True:
                pulled.append(1)
                yield b"x" * 65536

        with network(lambda request: httpx.Response(500, content=endless())):
            result = await safe_fetch.fetch("https://shop.example/")

        assert (result.status_code, result.content, pulled) == (500, b"", [])

    @pytest.mark.asyncio
    async def test_text_uses_the_charset_the_answer_names(self, dns):
        dns.answers("shop.example", [PUBLIC])
        page = "<p>Prix: 12,50 \u20ac</p>"

        with network(
            lambda request: httpx.Response(
                200, content=page.encode("cp1252"), headers={"Content-Type": "text/html; charset=windows-1252"}
            )
        ):
            assert (await safe_fetch.fetch("https://shop.example/")).text() == page
        with network(lambda request: httpx.Response(200, content=page.encode(), headers={"Content-Type": "text/html"})):
            assert (await safe_fetch.fetch("https://shop.example/")).text() == page


TEN_MIB = 10 * 1024 * 1024
# Bodies of 10 MiB (the default byte cap) that are not UTF-8, by what json.loads made of them.
NOT_UTF_8 = {
    "UTF-16 lone surrogates": (codecs.BOM_UTF16_LE, b"\x00\xd8", b""),
    "UTF-8-encoded surrogates": (b"", b"\xed\xa0\x80", b""),
    "UTF-32 lone surrogates": (codecs.BOM_UTF32_LE, b"\x00\xd8\x00\x00", b""),
    "an object whose string holds UTF-8-encoded surrogates": (b'{"title": "', b"\xed\xa0\x80", b'"}'),
}


def not_utf_8(kind: str) -> bytes:
    start, unit, end = NOT_UTF_8[kind]
    return start + unit * ((TEN_MIB - len(start) - len(end)) // len(unit)) + end


class TestJson:
    @pytest.mark.asyncio
    async def test_a_woocommerce_store_api_list_is_returned_as_it_is(self, dns):
        dns.answers("shop.example", [PUBLIC])
        products = [{"id": 1, "name": "Mug", "prices": {"price": "1250", "currency_code": "EUR"}}]

        with network(lambda request: ok(products)) as net:
            data = await safe_fetch.fetch_json("https://shop.example/wp-json/wc/store/v1/products?per_page=30")

        assert data == products
        assert net.urls == ["https://shop.example/wp-json/wc/store/v1/products?per_page=30"]

    @pytest.mark.asyncio
    async def test_an_answer_that_is_not_2xx_raises_with_its_status_and_is_not_read(self, dns):
        dns.answers("shop.example", [PUBLIC])

        with network(lambda request: httpx.Response(404, text="Secret remote text")):
            with pytest.raises(safe_fetch.HTTPStatusError) as refused:
                await safe_fetch.fetch_json("https://shop.example/")

        assert refused.value.status_code == 404
        assert "404" not in str(refused.value) and "Secret" not in str(refused.value)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("values", "parsed"), [(1000, True), (1001, False)])
    async def test_a_document_with_more_values_than_allowed_is_refused_unparsed(self, dns, values, parsed):
        dns.answers("shop.example", [PUBLIC])
        document = b"[" + b"0," * (values - 1) + b"0]"  # "[" and values - 1 commas: `values` counted
        loads = []
        real_loads = json.loads

        def counting_loads(content):
            loads.append(len(content))
            return real_loads(content)

        with (
            network(lambda request: httpx.Response(200, content=document)),
            patch("core.safe_fetch.json.loads", side_effect=counting_loads),
        ):
            if parsed:
                assert len(await safe_fetch.fetch_json("https://shop.example/", max_json_tokens=1000)) == values
            else:
                with pytest.raises(safe_fetch.ResponseRefusedError, match="too many values"):
                    await safe_fetch.fetch_json("https://shop.example/", max_json_tokens=1000)

        assert loads == ([len(document)] if parsed else [])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("document", "parsed"),
        [
            (b"[" + b"{}," * 499 + b"{}]", True),  # "[", 500 "{" and 499 ",": 1,000 counted
            (b"[" + b"{}," * 500 + b"{}]", False),  # 1,002
            (b"{" + b'"a":0,' * 499 + b'"a":0}', True),  # "{", 500 ":" and 499 ",": 1,000
            (b"{" + b'"a":0,' * 500 + b'"a":0}', False),  # 1,002
        ],
    )
    async def test_objects_and_their_members_are_counted_as_values_too(self, document, parsed):
        if parsed:
            await safe_fetch.parse_json(document, max_tokens=1000)
        else:
            with pytest.raises(safe_fetch.ResponseRefusedError, match="too many values"):
                await safe_fetch.parse_json(document, max_tokens=1000)

    def test_the_default_value_bound_leaves_room_for_a_large_honest_catalogue(self):
        """250 products with 250 variants each: about 9.5 MB and 1.2 million values, close to the byte cap."""
        variant = {
            "price": "10.00",
            "option1": "M",
            "option2": "Red",
            "inventory_quantity": 3,
            "grams": 100,
            "taxable": True,
            "barcode": None,
        }
        catalogue = {
            "products": [
                {"title": f"Product {i}", "variants": [{"id": j, "sku": f"S{i}-{j}", **variant} for j in range(250)]}
                for i in range(250)
            ]
        }
        document = json.dumps(catalogue).encode()
        assert 9_000_000 < len(document) < safe_fetch.DEFAULT_MAX_BYTES
        assert safe_fetch._decode_json(document, safe_fetch.DEFAULT_MAX_JSON_TOKENS) == catalogue
        # ... while a body of nothing but tiny values, at the same byte cap, holds far more.
        flood = b"[" + b"[]," * (safe_fetch.DEFAULT_MAX_BYTES // 3 - 1) + b"[]]"
        with pytest.raises(safe_fetch.ResponseRefusedError):
            safe_fetch._decode_json(flood, safe_fetch.DEFAULT_MAX_JSON_TOKENS)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("size", "in_a_worker_thread"), [(1000, False), (safe_fetch.JSON_INLINE_BYTES + 1, True)])
    async def test_a_large_document_is_parsed_in_a_worker_thread(self, size, in_a_worker_thread):
        document = json.dumps("x" * (size - 2)).encode()
        threads = []
        real_loads = json.loads

        def recording_loads(content):
            threads.append(threading.current_thread())
            return real_loads(content)

        with patch("core.safe_fetch.json.loads", side_effect=recording_loads):
            assert len(await safe_fetch.parse_json(document)) == size - 2

        assert (threads[0] is not threading.main_thread()) is in_a_worker_thread

    @pytest.mark.asyncio
    @pytest.mark.parametrize("body", [b"", b"<html>", b'{"a": ', b"\xff\xfe\xfd", b"[" * 100_000 + b"]" * 100_000])
    async def test_a_body_that_is_not_json_is_refused(self, body):
        with pytest.raises(safe_fetch.ResponseRefusedError, match="not valid JSON"):
            await safe_fetch.parse_json(body)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("kind", sorted(NOT_UTF_8))
    @pytest.mark.usefixtures("gc_paused")
    async def test_a_body_that_is_not_utf_8_is_refused_at_once_whatever_its_size(self, kind):
        """
        json.loads, handed bytes, picks UTF-16 or UTF-32 from the first bytes, and decodes
        those and UTF-8 with an error handler that runs once for every lone surrogate: each
        of these bodies, without a single value for the value bound to count, held the loop
        about 1 to 2 s, and the last was even accepted. A body is decoded as UTF-8 first,
        strictly.
        """
        content = not_utf_8(kind)
        assert len(content) <= safe_fetch.DEFAULT_MAX_BYTES

        started = time.process_time()  # every thread: a large document is parsed in a worker thread
        with pytest.raises(safe_fetch.ResponseRefusedError, match="not valid JSON") as refused:
            await safe_fetch.parse_json(content)
        spent = time.process_time() - started

        assert isinstance(refused.value.__cause__, UnicodeDecodeError)
        assert refused.value.__cause__.start < 16  # the first byte that is not UTF-8, near the start
        assert spent < 0.1

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("gc_paused")
    async def test_a_store_answering_in_utf_16_is_refused_at_once(self, dns):
        dns.answers("shop.example", [PUBLIC])

        with network(lambda request: httpx.Response(200, content=not_utf_8("UTF-16 lone surrogates"))):
            started = time.process_time()
            with pytest.raises(safe_fetch.ResponseRefusedError, match="not valid JSON"):
                await safe_fetch.fetch_json("https://shop.example/products.json")
            spent = time.process_time() - started

        assert spent < 0.2  # 10 MiB read and refused

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("content", "value"),
        [
            (
                '{"title": "Café crème – 12,50 €", "tags": ["日本語", "Ünïcödé"]}'.encode(),
                {"title": "Café crème – 12,50 €", "tags": ["日本語", "Ünïcödé"]},
            ),
            # Escapes are JSON's own business: the parser decodes them, no codec does.
            (b'{"emoji": "\\ud83d\\ude00", "lone": "\\ud800"}', {"emoji": "\U0001f600", "lone": "\ud800"}),
            (codecs.BOM_UTF8 + b'{"a": [1, 2.5, null]}', {"a": [1, 2.5, None]}),  # a BOM, as json.loads takes it
            # Over JSON_INLINE_BYTES: in a worker thread, the same way.
            (codecs.BOM_UTF8 + json.dumps({"t": "é" * 200_000}, ensure_ascii=False).encode(), {"t": "é" * 200_000}),
        ],
    )
    async def test_utf_8_bodies_are_parsed_as_before(self, content, value):
        assert await safe_fetch.parse_json(content) == value


def answer_in(content_type: str | None, content: bytes) -> safe_fetch.FetchResult:
    headers = httpx.Headers({} if content_type is None else {"Content-Type": content_type})
    return safe_fetch.FetchResult(200, "https://shop.example/", headers, content)


class TestText:
    """FetchResult.text(): the remote names the charset, and so would choose the decoder and its cost."""

    @pytest.mark.parametrize(
        ("content_type", "text", "written_in"),
        [
            ("text/html; charset=windows-1252", "Prix\u00a0: 12,50 \u20ac", "cp1252"),
            ("text/html;charset=ISO-8859-1", "Gr\u00fc\u00dfe", "latin_1"),
            ('text/html; charset="Shift_JIS"', "\u4fa1\u683c 1,980\u5186", "shift_jis"),
            ("text/html; Charset = koi8-r", "\u0426\u0435\u043d\u0430: 990 \u0440\u0443\u0431.", "koi8_r"),
            ("text/html; charset='GB2312'", "\u4ef7\u683c", "gb2312"),
            ("text/html; charset=euc-kr", "\uac00\uaca9", "euc_kr"),
            ("text/html; charset=iso-8859-15", "12,50 \u20ac", "iso8859_15"),
            ("application/json; charset=utf-8", "12,50 \u20ac", "utf_8"),
            ("text/html", "12,50 \u20ac", "utf_8"),
            (None, "12,50 \u20ac", "utf_8"),
        ],
    )
    def test_the_charset_the_answer_names_is_used_when_it_is_listed(self, content_type, text, written_in):
        assert answer_in(content_type, text.encode(written_in)).text() == text

    @pytest.mark.parametrize("codec", sorted(safe_fetch._TEXT_CODECS))
    def test_each_listed_charset_decodes_as_python_decodes_it(self, codec):
        """The single-byte sets through their table, every byte included: the same text, U+FFFD where Python puts it."""
        content = bytes(range(256)) * 2 + "Price 12.50".encode(codec)
        assert answer_in(f"text/html; charset={codec}", content).text() == content.decode(codec, errors="replace")

    @pytest.mark.parametrize(
        "charset",
        [
            "punycode",  # decodes in time quadratic in the length
            "idna",  # raises with errors="replace"
            "undefined",  # raises whatever it is given
            "utf-7",
            "unicode_escape",
            "base64",  # not a text codec
            "rot13",
            "utf-16",  # an error handler call for every bad unit
            "utf-32",
            "x-no-such-charset",
            "../../etc/passwd",
            "a" * 50,
        ],
    )
    def test_a_charset_that_is_not_listed_is_read_as_utf_8(self, charset):
        content = "caf\u00e9 \\u0041 +AGE- abc-\u20ac".encode() + b"\xff"
        assert answer_in(f"text/html; charset={charset}", content).text() == content.decode("utf-8", errors="replace")

    @pytest.mark.parametrize(
        "content_type",
        ["text/html; xcharset=koi8-r", 'text/html; name="charset=koi8-r"', "koi8-r", "text/html; charset*=koi8-r"],
    )
    def test_a_content_type_without_a_charset_parameter_is_read_as_utf_8(self, content_type):
        content = "\u0426\u0435\u043d\u0430".encode("koi8_r")
        assert answer_in(content_type, content).text() == content.decode("utf-8", errors="replace")

    @pytest.mark.usefixtures("gc_paused")
    def test_a_charset_whose_codec_is_slow_costs_nothing(self):
        """Python's punycode decoder takes time quadratic in the length: 1.5 s for 200 KB, an hour for 10 MiB."""
        content = b"abc-" + b"a" * 1_000_000
        assert safe_fetch._codec_name("text/html; charset=punycode") == "utf_8"

        started = time.thread_time()
        text = answer_in("text/html; charset=punycode", content).text()
        spent = time.thread_time() - started

        assert text == content.decode()
        assert spent < 0.1

    @pytest.mark.usefixtures("gc_paused")
    def test_a_long_content_type_costs_nothing(self):
        """email.message parsed it in time quadratic in its length: 93 KiB of quoted ";" took 7 s."""
        content_type = 'text/html; a="' + ";" * 92_000 + '"; charset=koi8-r'

        started = time.thread_time()
        text = answer_in(content_type, b"<p>ok</p>").text()
        spent = time.thread_time() - started

        assert text == "<p>ok</p>"
        assert spent < 0.1
        assert safe_fetch._codec_name(content_type) == "utf_8"  # a charset past the first KiB is not looked for

    def test_the_listed_charsets_are_exactly_these(self):
        """
        Adding a codec to the list needs its cost measured first, on the bytes it handles
        worst (see the next test). UTF-16 and UTF-32 were left out for theirs: UTF-16-LE takes
        0.25 s over 2 MiB of lone surrogates, a fifth of the default byte cap (measured).
        """
        assert safe_fetch._REPLACING_CODECS == {
            "ascii",
            "utf_8",
            "latin_1",
            "big5",
            "big5hkscs",
            "cp932",
            "cp949",
            "cp950",
            "euc_jp",
            "euc_kr",
            "gb2312",
            "gbk",
            "gb18030",
            "shift_jis",
        }
        assert safe_fetch._SINGLE_BYTE_CODECS == {
            *(f"cp{number}" for number in (866, 874, 1250, 1251, 1252, 1253, 1254, 1255, 1256, 1257, 1258)),
            *(f"iso8859_{number}" for number in (2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 14, 15, 16)),
            "koi8_r",
            "koi8_u",
            "mac_roman",
            "tis_620",
        }
        assert safe_fetch._TEXT_CODECS == safe_fetch._REPLACING_CODECS | safe_fetch._SINGLE_BYTE_CODECS
        assert len(safe_fetch._TEXT_CODECS) == 43

    @pytest.mark.usefixtures("gc_paused")
    def test_every_listed_charset_decodes_the_bytes_it_handles_worst_in_linear_time(self):
        """
        A body the remote fills with bytes its charset leaves undefined: Python's own decoding
        of a single-byte set calls an error handler for each (1 s for 4 MiB); the table does not.
        A multi-byte codec is given each of several hostile bodies, and its slowest counts:
        lone surrogates (what UTF-16 handles worst), runs of lead bytes and of bytes no
        codec defines, escape sequences (what ISO-2022 codecs handle worst), and GB18030's
        four-byte sequences at the end of the table its decoder looks them up in a range at a
        time (0.07 s for 2 MiB on an idle machine, the slowest; the others take at most 0.04 s).
        """
        size = 2 * 1024 * 1024
        multi_byte_worst = [
            b"\xe0\xff\x9d\x81\x8f\xf0\x90\x80\x8f\xc3\x80\xc3\xff\x8e\xff\xe0\x8f\x81\xf0\x7f\xe0",
            b"\x00\xdc",  # lone low surrogates in UTF-16-LE
            b"\x00\xd8",  # lone high surrogates
            b"\xff",
            b"\x80",
            b"\x81",
            b"\x8e",
            b"\x1b$B",  # ISO-2022-JP's switch to JIS X 0208, again and again
            b"\x84\x31\xa4\x39",  # GB18030: U+FFFF, the last of the ranges looked through
        ]
        slowest = (0.0, "", b"")
        for codec in sorted(safe_fetch._TEXT_CODECS):
            if codec in safe_fetch._SINGLE_BYTE_CODECS:
                table = bytes(range(256)).decode(codec, errors="replace")
                undefined = [byte for byte in range(256) if table[byte] == "\ufffd"]
                patterns = [bytes(undefined[:1]) or b"\x80"]
            else:
                patterns = multi_byte_worst
            for pattern in patterns:
                content = (pattern * (size // len(pattern) + 1))[:size]
                answer = answer_in(f"text/html; charset={codec}", content)
                started = time.thread_time()
                answer.text()
                slowest = max(slowest, (time.thread_time() - started, codec, pattern))

        assert slowest[0] < 0.3, slowest

    @pytest.mark.parametrize("codec", sorted(safe_fetch._TEXT_CODECS))
    @pytest.mark.parametrize("piece", [1, 2, 3, 5, 7])
    def test_a_body_decoded_a_piece_at_a_time_is_the_text_it_decodes_into_whole(self, codec, piece):
        """
        A sequence cut by the end of a piece is decoded with the next: pieces of a few bytes
        cut every one somewhere.
        """
        generator = random.Random(f"{codec}-{piece}")
        single = [bytes([byte]) for byte in range(256)]
        sequences = [
            b"\x84\x31\xa4\x39",  # GB18030, four bytes
            b"\x81\x30\x81\x30",
            b"\xe2\x82\xac",  # UTF-8, three bytes
            b"\xf0\x9f\x98\x80",
            b"\xed\xa0\x80",  # a surrogate in UTF-8: replaced
            b"\x1b$B",
            b"\x8e\xa1",  # EUC-JP, half-width katakana
            b"\x8f\xa2\xaf",  # EUC-JP, JIS X 0212
            "\u4fa1\u683c 1,980\u5186".encode(codec, errors="replace"),
        ]
        with patch.object(safe_fetch, "_DECODE_PIECE_BYTES", piece):
            for _ in range(100):
                content = b"".join(
                    generator.choice(single if generator.random() < 0.5 else sequences)
                    for _ in range(generator.randint(0, 30))
                )
                text = answer_in(f"text/html; charset={codec}", content).text()
                assert text == content.decode(codec, errors="replace"), content

    @pytest.mark.usefixtures("gc_paused")
    @pytest.mark.parametrize("codec", [*sorted(safe_fetch._REPLACING_CODECS), "cp1252"])
    def test_no_call_decodes_more_than_a_piece_of_the_body(self, codec):
        """
        Each call holds the GIL for as long as it runs: GB18030's slowest bytes took 0.14 s for
        4 MiB in one call; a piece of 256 KiB of them takes 9 ms, on an idle machine.
        """
        content = (b"\x84\x31\xa4\x39" if codec == "gb18030" else b"\xe2\x82\xac\x80") * (1024 * 1024)
        calls = []

        def timed(decode):
            def call(data, *args, **kwargs):
                started = time.thread_time()
                try:
                    return decode(data, *args, **kwargs)
                finally:
                    calls.append((len(data), time.thread_time() - started))

            return call

        def incremental(name):
            factory = codecs.getincrementaldecoder(name)

            def make(errors="strict"):
                decoder = factory(errors=errors)
                return SimpleNamespace(decode=timed(decoder.decode))

            return make

        recording = SimpleNamespace(charmap_decode=timed(codecs.charmap_decode), getincrementaldecoder=incremental)
        with patch.object(safe_fetch, "codecs", recording):
            text = answer_in(f"text/html; charset={codec}", content).text()

        assert text == content.decode(codec, errors="replace")
        assert safe_fetch._DECODE_PIECE_BYTES == 256 * 1024
        assert len(calls) >= len(content) // safe_fetch._DECODE_PIECE_BYTES
        assert max(size for size, _spent in calls) <= safe_fetch._DECODE_PIECE_BYTES
        assert max(spent for _size, spent in calls) < 0.05, max(calls, key=lambda call: call[1])


class TestErrorsSayNothingTheRemoteSaid:
    @pytest.mark.asyncio
    async def test_a_transport_error_becomes_a_fixed_message_with_the_original_as_cause(self, dns):
        dns.answers("shop.example", [PUBLIC])

        def refuse(request):
            raise httpx.ReadError("Secret remote text \x1b[2J")

        with network(refuse):
            with pytest.raises(safe_fetch.FetchFailedError) as failed:
                await safe_fetch.fetch("https://shop.example/")

        assert str(failed.value) == "the request to the remote host failed"
        assert failed.value.category == "connection_failed"
        assert isinstance(failed.value.__cause__, httpx.ReadError)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            # anyio lets an ssl.SSLError out as it is, and httpcore does not translate it
            ssl.SSLError(1, "[SSL: DECRYPTION_FAILED_OR_BAD_RECORD_MAC] bad record mac \x1b[2J"),
            # httpx lets the idna package's errors out as they are (a UnicodeError)
            idna.IDNAError("Codepoint U+1F4A9 not allowed \x1b[2J"),
        ],
    )
    async def test_errors_httpx_does_not_wrap_become_the_same_fixed_message(self, dns, error):
        dns.answers("shop.example", [PUBLIC])

        def fail(request):
            raise error

        with network(fail):
            with pytest.raises(safe_fetch.FetchFailedError) as failed:
                await safe_fetch.fetch("https://shop.example/")

        assert str(failed.value) == "the request to the remote host failed"
        assert failed.value.__cause__ is error

    @pytest.mark.parametrize(
        "error_type",
        [
            safe_fetch.UnsafeUrlError,
            safe_fetch.UnresolvableHostError,
            safe_fetch.ResponseRefusedError,
            safe_fetch.FetchTimeoutError,
            safe_fetch.FetchFailedError,
            safe_fetch.HTTPStatusError,
        ],
    )
    def test_every_error_is_a_safe_fetch_error_with_a_category(self, error_type):
        assert issubclass(error_type, safe_fetch.SafeFetchError)
        assert error_type.category.isidentifier()


# ═════════════════════════════════════════════════════════════════════════════
# A caller's own client on the pinned transport (the WooCommerce client's case)
# ═════════════════════════════════════════════════════════════════════════════


class TestPinnedTransportUnderACallersClient:
    @pytest.mark.asyncio
    async def test_an_authenticated_request_goes_to_the_checked_address_only(self, dns):
        dns.answers("store.example", [PUBLIC], ["10.0.0.5"])

        with network(lambda request: ok([])) as net:
            async with httpx.AsyncClient(transport=safe_fetch.PinnedTransport(), timeout=5) as client:
                response = await client.get(
                    "https://store.example/wp-json/wc/v3/products",
                    params={"consumer_key": "ck", "consumer_secret": "cs"},
                    headers={"Authorization": "Basic Y2s6Y3M="},
                )
                with pytest.raises(safe_fetch.UnsafeUrlError):  # the next request's lookup answers internal
                    await client.put("https://store.example/wp-json/wc/v3/products/1", json={"regular_price": "9"})

        assert response.status_code == 200
        assert net.addresses == [PUBLIC]
        assert net.requests[0].headers["authorization"] == "Basic Y2s6Y3M="
        assert net.urls == ["https://store.example/wp-json/wc/v3/products?consumer_key=ck&consumer_secret=cs"]
        assert dns.lookups == ["store.example", "store.example"]  # every request checked anew

    @pytest.mark.asyncio
    async def test_an_unresolvable_or_internal_store_is_refused_before_anything_is_sent(self, dns):
        dns.answers("internal.example", ["192.168.1.10"])

        with network(lambda request: ok()) as net:
            async with httpx.AsyncClient(transport=safe_fetch.PinnedTransport()) as client:
                with pytest.raises(safe_fetch.UnresolvableHostError):
                    await client.get("https://gone.example/")
                with pytest.raises(safe_fetch.UnsafeUrlError):
                    await client.get("https://internal.example/")
                with pytest.raises(safe_fetch.UnsafeUrlError):
                    await client.get("http://127.0.0.1:8080/")

        assert net.requests == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        ["https://a..b.example/", "https://" + "a" * 64 + ".example/", "ftp://store.example/", "ws://store.example/"],
    )
    async def test_the_transport_checks_the_scheme_and_the_host_itself(self, dns, url):
        """A caller's client hands it URLs no one else checked: nothing is looked up, nothing sent."""
        dns.answers("store.example", [PUBLIC])

        with network(lambda request: ok()) as net:
            async with httpx.AsyncClient(transport=safe_fetch.PinnedTransport()) as client:
                with pytest.raises(safe_fetch.UnsafeUrlError):
                    await client.get(url)

        assert dns.lookups == []
        assert net.requests == []

    @pytest.mark.asyncio
    async def test_redirects_the_client_follows_are_checked_hop_by_hop(self, dns):
        dns.answers("store.example", [PUBLIC])

        with network(in_turn(redirect("http://169.254.169.254/latest/meta-data/"), ok())) as net:
            async with httpx.AsyncClient(transport=safe_fetch.PinnedTransport(), follow_redirects=True) as client:
                with pytest.raises(safe_fetch.UnsafeUrlError):
                    await client.get("https://store.example/")

        assert net.addresses == [PUBLIC]

    @pytest.mark.asyncio
    async def test_connections_are_never_shared_between_names(self, dns):
        dns.answers("one.example", [PUBLIC])
        dns.answers("two.example", [PUBLIC])  # the same address

        with network(lambda request: ok()) as net:
            async with httpx.AsyncClient(transport=safe_fetch.PinnedTransport()) as client:
                await client.get("https://one.example/")
                await client.get("https://one.example/again")
                await client.get("https://two.example/")

        assert net.transports_made == 2  # one pool per name: a TLS session for one is never used for the other
        assert [request.extensions["sni_hostname"] for request in net.requests] == [
            "one.example",
            "one.example",
            "two.example",
        ]

    @pytest.mark.asyncio
    async def test_every_pool_of_connections_opened_is_closed_with_the_transport(self, dns):
        """Left open, a fetch, or a caller's long-lived client, would keep its keep-alive connections and sockets."""
        dns.answers("one.example", [PUBLIC])
        dns.answers("two.example", [PUBLIC])

        with network(in_turn(redirect("https://two.example/"), ok(), redirect("https://two.example/"), ok())) as net:
            await safe_fetch.fetch("https://one.example/")
            assert (net.transports_made, len(net.closed)) == (2, 2)
            await safe_fetch.fetch_json("https://one.example/")
            assert (net.transports_made, len(net.closed)) == (4, 4)

        with network(lambda request: ok()) as net:
            async with httpx.AsyncClient(transport=safe_fetch.PinnedTransport()) as client:
                await client.get("https://one.example/")
                await client.get("https://two.example/")
                assert (net.transports_made, net.closed) == (2, [])  # open while the client is
            assert (net.transports_made, len(net.closed)) == (2, 2)
            assert len(set(map(id, net.closed))) == 2  # each one, once


# ═════════════════════════════════════════════════════════════════════════════
# TLS settings
# ═════════════════════════════════════════════════════════════════════════════


class TestTlsSettings:
    def test_one_context_per_thread_with_the_fetchs_settings(self):
        mine = safe_fetch._tls_context()
        assert safe_fetch._tls_context() is mine
        elsewhere = []
        thread = threading.Thread(target=lambda: elsewhere.append(safe_fetch._tls_context()))
        thread.start()
        thread.join()
        assert elsewhere[0] is not mine

        fresh = safe_fetch._new_tls_context()
        assert [cipher["name"] for cipher in mine.get_ciphers()] == [cipher["name"] for cipher in fresh.get_ciphers()]
        assert mine.options == fresh.options
        assert mine.options & ssl.OP_NO_RENEGOTIATION
        assert (mine.verify_mode, mine.check_hostname) == (ssl.CERT_REQUIRED, True)

    @pytest.mark.parametrize(
        "verify",
        [False, True, "/etc/ssl/cert.pem", ssl._create_unverified_context(), ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)],
    )
    def test_verification_cannot_be_switched_off(self, verify):
        if isinstance(verify, ssl.SSLContext) and verify.check_hostname:
            verify.check_hostname = False  # PROTOCOL_TLS_CLIENT checks host names unless told not to
        with pytest.raises(ValueError, match="against the host name"):
            safe_fetch.PinnedTransport(verify=verify)

    def test_a_context_that_verifies_the_name_is_accepted(self):
        safe_fetch.PinnedTransport(verify=safe_fetch._new_tls_context())

    @pytest.mark.asyncio
    async def test_the_connections_get_the_fetchs_tls_settings(self, dns):
        dns.answers("shop.example", [PUBLIC])
        given = []

        def wire(verify):
            given.append(verify)
            return httpx.MockTransport(lambda request: ok())

        with patch("core.safe_fetch._wire_transport", side_effect=wire):
            await safe_fetch.fetch("https://shop.example/")

        assert given == [safe_fetch._tls_context()]


# ═════════════════════════════════════════════════════════════════════════════
# TLS post-handshake floods, and honest TLS stores
# ═════════════════════════════════════════════════════════════════════════════
#
# After a normal handshake a hostile store can send TLS messages that carry no
# application data: TLS 1.3 NewSessionTickets and KeyUpdates, TLS 1.2 HelloRequests.
# OpenSSL processes each of them on the event loop, and puts no limit on their number:
# 650,000 tickets cost 12 s of loop CPU, and the fetch still succeeded. No server library
# sends them in bulk, so the store below writes those records itself: Python's ssl does
# the server side of the handshake over memory buffers, the keylog hands over the
# server's traffic secret, and the records are sealed here with `cryptography`.


def _expand_label(secret: bytes, label: bytes, length: int, algorithm) -> bytes:
    full = b"tls13 " + label
    info = length.to_bytes(2, "big") + bytes([len(full)]) + full + b"\x00"
    return HKDFExpand(algorithm=algorithm, length=length, info=info).derive(secret)


class _Tls13Records:
    """Records the server writes after the handshake (it sent no ticket, so its first is number 0)."""

    SUITES = {
        "TLS_AES_128_GCM_SHA256": (hashes.SHA256, 16, AESGCM),
        "TLS_AES_256_GCM_SHA384": (hashes.SHA384, 32, AESGCM),
        "TLS_CHACHA20_POLY1305_SHA256": (hashes.SHA256, 32, ChaCha20Poly1305),
    }

    def __init__(self, secret: bytes, suite: str):
        algorithm, self._key_length, self._aead = self.SUITES[suite]
        self._algorithm = algorithm()
        self._use(secret)

    def _use(self, secret: bytes) -> None:
        self._secret = secret
        self._iv = _expand_label(secret, b"iv", 12, self._algorithm)
        self._cipher = self._aead(_expand_label(secret, b"key", self._key_length, self._algorithm))
        self._sequence = 0

    def record(self, content: bytes, content_type: int) -> bytes:
        inner = content + bytes([content_type])
        header = b"\x17\x03\x03" + (len(inner) + 16).to_bytes(2, "big")
        nonce = bytes(a ^ b for a, b in zip(self._iv, self._sequence.to_bytes(12, "big")))
        self._sequence += 1
        return header + self._cipher.encrypt(nonce, inner, header)

    def key_update(self) -> bytes:
        sealed = self.record(b"\x18\x00\x00\x01\x01", 0x16)  # KeyUpdate(update_requested)
        self._use(_expand_label(self._secret, b"traffic upd", self._algorithm.digest_size, self._algorithm))
        return sealed


class _Tls12Records:
    """AES-128-GCM records the server writes after its Finished (record number 0)."""

    def __init__(self, master: bytes, client_random: bytes, server_random: bytes):
        block = self._prf(master, b"key expansion", server_random + client_random, 40)
        self._cipher, self._salt, self._sequence = AESGCM(block[16:32]), block[36:40], 1

    @staticmethod
    def _prf(secret: bytes, label: bytes, seed: bytes, length: int) -> bytes:
        def mac(data: bytes) -> bytes:
            digest = hmac.HMAC(secret, hashes.SHA256())
            digest.update(data)
            return digest.finalize()

        out, a = b"", mac(label + seed)
        while len(out) < length:
            out += mac(a + label + seed)
            a = mac(a)
        return out[:length]

    def record(self, content: bytes, content_type: int) -> bytes:
        explicit = self._sequence.to_bytes(8, "big")
        aad = explicit + bytes([content_type]) + b"\x03\x03" + len(content).to_bytes(2, "big")
        body = explicit + self._cipher.encrypt(self._salt + explicit, content, aad)
        self._sequence += 1
        return bytes([content_type]) + b"\x03\x03" + len(body).to_bytes(2, "big") + body


def _minimal_session_ticket(number: int) -> bytes:
    body = (7200).to_bytes(4, "big") + (number & 0xFFFFFFFF).to_bytes(4, "big") + b"\x00" + b"\x00\x01T" + b"\x00\x00"
    return b"\x04" + len(body).to_bytes(3, "big") + body  # 18 bytes


class FloodingStore:
    """A TLS store on 127.0.0.1, in a thread of its own, that floods post-handshake messages before its answer."""

    def __init__(self, directory, certificate: tuple[str, str], flood: str, count: int):
        self.flood, self.count = flood, count
        self.planned_bytes = 0
        self.ended = "not connected"
        self._keylog = directory / "keylog.txt"
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        if flood == "hello_requests":
            context.maximum_version = ssl.TLSVersion.TLSv1_2
            context.set_ciphers("ECDHE-ECDSA-AES128-GCM-SHA256")
        else:
            context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(*certificate)
        context.num_tickets = 0
        context.keylog_filename = str(self._keylog)
        self._context = context
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(10)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._listener.close()
        self._thread.join(10)

    def _secret(self, label: str, client_random: bytes) -> bytes:
        wanted = f"{label} {client_random.hex()}"
        for _ in range(400):
            lines = self._keylog.read_text().splitlines() if self._keylog.exists() else []
            for line in lines:
                if line.startswith(wanted):
                    return bytes.fromhex(line.split()[2])
            time.sleep(0.005)
        raise RuntimeError("secret not in the keylog")

    def _serve(self) -> None:
        try:
            connection, _ = self._listener.accept()
        except OSError:
            return
        with connection:
            try:
                self._handle(connection)
                self.ended = "answered"
            except (OSError, ssl.SSLError, RuntimeError) as exc:
                self.ended = type(exc).__name__

    def _handle(self, connection: socket.socket) -> None:
        connection.settimeout(10)
        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        tls = self._context.wrap_bio(incoming, outgoing, server_side=True)
        client_hello = server_hello = b""
        while True:
            try:
                tls.do_handshake()
                break
            except ssl.SSLWantReadError:
                pending = outgoing.read()
                if pending:
                    server_hello = server_hello or pending
                    connection.sendall(pending)
                data = connection.recv(65536)
                if not data:
                    raise ConnectionError("the client left during the handshake") from None
                client_hello = client_hello or data
                incoming.write(data)
        connection.sendall(outgoing.read())
        request = b""
        while b"\r\n\r\n" not in request:
            try:
                request += tls.read(65536)
            except ssl.SSLWantReadError:
                data = connection.recv(65536)
                if not data:
                    raise ConnectionError("the client left before its request") from None
                incoming.write(data)

        def drain():  # the client answers KeyUpdates and HelloRequests; take what it says, until it hangs up
            try:
                while connection.recv(65536):
                    pass
            except OSError:
                pass

        drainer = threading.Thread(target=drain, daemon=True)
        drainer.start()
        client_random = client_hello[11:43]  # record header, handshake header, version
        if tls.version() == "TLSv1.2":
            master = self._secret("CLIENT_RANDOM", client_random)
            records = _Tls12Records(master, client_random, server_hello[11:43])
        else:
            records = _Tls13Records(self._secret("SERVER_TRAFFIC_SECRET_0", client_random), tls.cipher()[0])

        batch = []
        if self.flood == "session_tickets":
            per_record = 16384 // 18
            for start in range(0, self.count, per_record):
                tickets = b"".join(
                    _minimal_session_ticket(n) for n in range(start, min(start + per_record, self.count))
                )
                batch.append(records.record(tickets, 0x16))
        elif self.flood == "key_updates":
            batch = [records.key_update() for _ in range(self.count)]
        else:  # hello_requests, TLS 1.2: 4,096 of them to a record
            for start in range(0, self.count, 4096):
                batch.append(records.record(b"\x00\x00\x00\x00" * min(4096, self.count - start), 0x16))
        flood = b"".join(batch)
        self.planned_bytes = len(flood)
        try:
            for start in range(0, len(flood), 65536):
                connection.sendall(flood[start : start + 65536])
            document = json.dumps(ONE_PRODUCT).encode()
            connection.sendall(records.record(response(b"200 OK", document), 0x17))
        finally:
            # Closing now would reset the connection under a client still busy with the flood,
            # and it would fail on that instead of on its own limit: wait until it hangs up.
            drainer.join(15)


@pytest.fixture
def socket_reads(monkeypatch):
    """Every read the fetch makes from a socket, in bytes."""
    reads = []
    count = safe_fetch._WireBudget._spend_from_socket

    def counting(self, size):
        reads.append(size)
        return count(self, size)

    monkeypatch.setattr(safe_fetch._WireBudget, "_spend_from_socket", counting)
    return reads


class TestTlsFloods:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("flood", "count"),
        [
            ("session_tickets", 60_000),  # 1.1 MB of tickets (TLS 1.3)
            ("key_updates", 20_000),  # 540 kB of KeyUpdate(update_requested), each answered by the client (TLS 1.3)
            ("hello_requests", 300_000),  # 1.2 MB of HelloRequests (TLS 1.2)
        ],
    )
    async def test_a_flood_is_refused_after_a_bounded_read(self, dns, tmp_path, socket_reads, flood, count):
        certificate = make_certificate(tmp_path, "shop.example")
        dns.answers("shop.example", ["127.0.0.1"])
        store = FloodingStore(tmp_path, certificate, flood, count)
        try:
            with trusting(certificate[0]), loopback_is_public():
                with pytest.raises(safe_fetch.ResponseRefusedError, match="TLS data that is no part of the answer"):
                    await safe_fetch.fetch_json(f"https://shop.example:{store.port}/products.json", deadline=15)
        finally:
            store.close()

        # The allowance of a fetch with one TLS connection: MAX_TLS_OVERHEAD_BYTES, and what its
        # handshake read, which those reads include (a few KB: one small certificate). Then the
        # read that crossed it, of 64 KiB at most.
        handshake = 16 * 1024
        bound = safe_fetch.MAX_TLS_OVERHEAD_BYTES + handshake + 65536
        assert safe_fetch.MAX_TLS_OVERHEAD_BYTES < sum(socket_reads) <= bound
        assert store.planned_bytes > bound  # the store had more to send than the client was willing to read

    @pytest.mark.asyncio
    @pytest.mark.parametrize("version", [ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3])
    @pytest.mark.parametrize("record_size", [16384, 1400])
    @pytest.mark.parametrize("catalogue_bytes", [2_000_000, 9_900_000])
    async def test_an_honest_tls_store_is_read(self, dns, tmp_path, version, record_size, catalogue_bytes):
        """A few session tickets (OpenSSL's default for TLS 1.3), records of 16 KiB or 1,400 bytes, 2 MB or 9.9 MB."""
        certificate = make_certificate(tmp_path, "shop.example")
        dns.answers("shop.example", ["127.0.0.1"])
        padding = (catalogue_bytes - 30_000) // 250
        catalogue = {
            "products": [
                {"title": f"Product {i}", "body_html": "x" * padding, "variants": [{"price": "19.99"}]}
                for i in range(250)
            ]
        }
        document = json.dumps(catalogue).encode()
        assert len(document) <= safe_fetch.DEFAULT_MAX_BYTES

        async def respond(send, request):
            reply = response(b"200 OK", document, b"Content-Type: application/json")
            for start in range(0, len(reply), record_size * 64):
                for piece in range(start, min(start + record_size * 64, len(reply)), record_size):
                    await send(reply[piece : piece + record_size], drain=False)  # one record each
                await send(b"")

        async with tls_store(certificate, respond, maximum_version=version) as (port, seen):
            with trusting(certificate[0]), loopback_is_public():
                data = await safe_fetch.fetch_json(f"https://shop.example:{port}/products.json", deadline=30)

        assert data == catalogue
        assert seen["sni"] == ["shop.example"]

    @pytest.mark.asyncio
    async def test_a_tls_1_2_store_that_prefers_cbc_is_read_over_aes_gcm(self, dns, tmp_path):
        """CBC records carry up to 77 bytes of framing: 9.9 MB in 1,400-byte records would cross the TLS bound."""
        certificate = make_certificate(tmp_path, "shop.example")
        dns.answers("shop.example", ["127.0.0.1"])
        catalogue = {
            "products": [
                {"title": f"Product {i}", "body_html": "x" * 39_000, "variants": [{"price": "1"}]} for i in range(250)
            ]
        }
        document = json.dumps(catalogue).encode()

        async def respond(send, request):
            reply = response(b"200 OK", document)
            for piece in range(0, len(reply), 1400):
                await send(reply[piece : piece + 1400], drain=False)
            await send(b"")

        store = tls_store(
            certificate,
            respond,
            maximum_version=ssl.TLSVersion.TLSv1_2,
            ciphers="ECDHE-ECDSA-AES256-SHA384:ECDHE-ECDSA-AES128-SHA256:ECDHE-ECDSA-AES128-GCM-SHA256",
        )
        async with store as (port, seen):
            with trusting(certificate[0]), loopback_is_public():
                data = await safe_fetch.fetch_json(f"https://shop.example:{port}/products.json", deadline=30)

        assert data == catalogue
        assert seen["suites"] == ["ECDHE-ECDSA-AES128-GCM-SHA256"]  # its preference was not on offer

    @pytest.mark.asyncio
    async def test_a_store_with_nothing_but_cbc_suites_is_refused_at_the_handshake(self, dns, tmp_path):
        """The cost of offering AEAD suites only: no TLS 1.2 server has lacked AES-GCM since OpenSSL 1.0.1."""
        certificate = make_certificate(tmp_path, "shop.example")
        dns.answers("shop.example", ["127.0.0.1"])

        store = tls_store(
            certificate, json_answer, maximum_version=ssl.TLSVersion.TLSv1_2, ciphers="ECDHE-ECDSA-AES128-SHA256"
        )
        async with store as (port, seen):
            with trusting(certificate[0]), loopback_is_public():
                with pytest.raises(safe_fetch.FetchFailedError):
                    await safe_fetch.fetch_json(f"https://shop.example:{port}/products.json", deadline=10)

        assert seen["requests"] == []


# ═════════════════════════════════════════════════════════════════════════════
# Room for each TLS handshake, not pooled over the fetch
# ═════════════════════════════════════════════════════════════════════════════
#
# Every TLS connection is lent TLS_HANDSHAKE_ALLOWANCE_BYTES while its handshake runs, and
# what the handshake read (that much at most) stays allowed for. It used to be 64 KiB per
# connection for the whole fetch: three redirects whose handshakes read 2 KB each left more
# than 180 KiB to the final answer, room for 10 MiB in 520-byte records, whose framing the
# 1/64 share does not cover (2 to 3 s of loop CPU, accepted).

WIRE_LIMIT = safe_fetch.DEFAULT_MAX_BYTES + safe_fetch.WIRE_BYTES_OVER_THE_BODY


class FakeSocketStream:
    """Stands in for the socket stream inside httpcore's: what TLS itself reads from. More reads can be queued."""

    def __init__(self, *reads: bytes):
        self.pending = list(reads)

    async def receive(self, max_bytes=65536):
        return self.pending.pop(0)


class FakeNetworkStream:
    """Stands in for the stream httpcore reads from: read() hands out prepared data."""

    def __init__(self, *reads: bytes):
        self.pending = list(reads)

    async def read(self, max_bytes, timeout=None):
        return self.pending.pop(0)


class FakePlainConnection(FakeNetworkStream):
    """httpcore's stream for a connection without TLS: each read() is one receive() from the socket."""

    def __init__(self, *reads: bytes):
        super().__init__()
        self._stream = FakeSocketStream(*reads)

    async def read(self, max_bytes, timeout=None):
        return await self._stream.receive(max_bytes)


async def tls_connection(budget, handshake: int, *, on_its_heels: int = 0, answer=()):
    """
    One TLS connection, step by step as httpcore announces it to the request's trace: TCP;
    a handshake that reads `handshake` bytes, and with them `on_its_heels` bytes of records
    the server sent right after it, which the TLS layer has not processed when the handshake
    ends; then the stream httpcore reads the answer from (`answer`, decrypted). Returns the
    socket stream, for more reads, and that stream.
    """
    tcp = FakeNetworkStream()
    tcp._stream = FakeSocketStream(b"h" * (handshake + on_its_heels))
    await budget.trace("connection.connect_tcp.complete", {"return_value": tcp})
    await budget.trace("connection.start_tls.started", {"server_hostname": "shop.example", "timeout": 15.0})
    await tcp._stream.receive()
    unprocessed = ssl.MemoryBIO()
    unprocessed.write(b"r" * on_its_heels)
    tls = FakeNetworkStream(*answer)
    tls._stream = SimpleNamespace(_read_bio=unprocessed)  # anyio's TLSStream, as httpcore's stream holds it
    await budget.trace("connection.start_tls.complete", {"return_value": tls})
    return tcp._stream, tls


async def read_up_to_the_allowance_and_one_byte_more(socket_stream, room: int) -> None:
    socket_stream.pending.extend([b"x" * (room - 65536), b"x" * 65536, b"x"])
    await socket_stream.receive()
    await socket_stream.receive()  # exactly the allowance, and not one byte of answer
    with pytest.raises(safe_fetch.ResponseRefusedError, match="TLS data that is no part of the answer"):
        await socket_stream.receive()


class TestRoomForEachHandshake:
    @pytest.mark.asyncio
    async def test_a_handshake_stays_allowed_for_by_what_it_read(self):
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        socket_stream, _ = await tls_connection(budget, 2_000)

        # 2,000 bytes allowed for, and read by the handshake: MAX_TLS_OVERHEAD_BYTES is left.
        await read_up_to_the_allowance_and_one_byte_more(socket_stream, safe_fetch.MAX_TLS_OVERHEAD_BYTES)

    @pytest.mark.asyncio
    async def test_room_a_handshake_did_not_use_is_not_left_to_the_next_connections(self):
        """Three redirects with cheap handshakes, then the answer's connection: no room is left over for it."""
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        for _ in range(3):
            await tls_connection(budget, 2_000)
        socket_stream, _ = await tls_connection(budget, 2_000)

        await read_up_to_the_allowance_and_one_byte_more(socket_stream, safe_fetch.MAX_TLS_OVERHEAD_BYTES)

    @pytest.mark.asyncio
    async def test_a_handshake_under_way_has_the_whole_allowance(self):
        """A certificate chain of 40 KB, sent in reads of any size: room for it while it comes."""
        allowance = safe_fetch.MAX_TLS_OVERHEAD_BYTES + safe_fetch.TLS_HANDSHAKE_ALLOWANCE_BYTES
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        tcp = FakeNetworkStream()
        tcp._stream = FakeSocketStream(*[b"h" * 65536] * (allowance // 65536), b"h")
        await budget.trace("connection.connect_tcp.complete", {"return_value": tcp})
        await budget.trace("connection.start_tls.started", {"server_hostname": "shop.example", "timeout": 15.0})

        for _ in range(allowance // 65536):
            await tcp._stream.receive()  # exactly the allowance during a handshake
        with pytest.raises(safe_fetch.ResponseRefusedError, match="TLS data that is no part of the answer"):
            await tcp._stream.receive()

    @pytest.mark.asyncio
    async def test_a_handshake_is_allowed_for_up_to_the_handshake_allowance(self):
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        socket_stream, _ = await tls_connection(budget, 100_000)

        room = safe_fetch.MAX_TLS_OVERHEAD_BYTES + safe_fetch.TLS_HANDSHAKE_ALLOWANCE_BYTES - 100_000
        socket_stream.pending.extend([b"x" * room, b"x"])
        await socket_stream.receive()
        with pytest.raises(safe_fetch.ResponseRefusedError, match="TLS data that is no part of the answer"):
            await socket_stream.receive()

    @pytest.mark.asyncio
    async def test_records_sent_on_the_heels_of_a_handshake_are_not_counted_as_part_of_it(self):
        """
        A server may send its answer, or anything else, right behind its last handshake
        message, and the TLS layer reads it with that message. Allowed for as part of the
        handshake, it brought back the room a handshake did not need (measured: a TLS 1.2
        store sending each answer with its Finished, after three redirects, had 10 MiB in
        800-byte records read, 1.5 s of loop CPU).
        """
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        socket_stream, tls = await tls_connection(budget, 2_000, on_its_heels=60_000, answer=[b"a" * 59_000])
        assert await tls.read(65536) == b"a" * 59_000  # what those records carried

        no_part_so_far = 2_000 + 60_000 - 59_000
        room = safe_fetch.MAX_TLS_OVERHEAD_BYTES + 2_000 + 59_000 // safe_fetch.TLS_OVERHEAD_SHARE - no_part_so_far
        socket_stream.pending.extend([b"x" * room, b"x"])
        await socket_stream.receive()  # exactly the allowance
        with pytest.raises(safe_fetch.ResponseRefusedError, match="TLS data that is no part of the answer"):
            await socket_stream.receive()

    @pytest.mark.asyncio
    async def test_a_handshake_that_failed_is_allowed_for_by_what_it_read(self):
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        tcp = FakeNetworkStream()
        tcp._stream = FakeSocketStream(b"h" * 2_000)
        await budget.trace("connection.connect_tcp.complete", {"return_value": tcp})
        await budget.trace("connection.start_tls.started", {"server_hostname": "shop.example", "timeout": 15.0})
        await tcp._stream.receive()
        await budget.trace("connection.start_tls.failed", {"exception": ssl.SSLError()})

        await read_up_to_the_allowance_and_one_byte_more(tcp._stream, safe_fetch.MAX_TLS_OVERHEAD_BYTES)

    @pytest.mark.asyncio
    async def test_the_tls_layer_keeps_what_it_has_not_processed_where_the_budget_looks(self, dns, tmp_path):
        """
        The records read with a handshake are found in anyio's TLSStream (its MemoryBIO),
        inside httpcore's stream: attributes of theirs. If they ever go, this fails.
        """
        certificate = make_certificate(tmp_path, "shop.example")
        dns.answers("shop.example", ["127.0.0.1"])
        found = []
        undecrypted = safe_fetch._undecrypted

        def looking(stream):
            found.append(type(getattr(getattr(stream, "_stream", None), "_read_bio", None)))
            return undecrypted(stream)

        async with tls_store(certificate, json_answer) as (port, _seen):
            with trusting(certificate[0]), loopback_is_public(), patch.object(safe_fetch, "_undecrypted", looking):
                data = await safe_fetch.fetch_json(f"https://shop.example:{port}/products.json", deadline=10)

        assert data == ONE_PRODUCT
        assert found == [ssl.MemoryBIO]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("record_size", "read"), [(520, False), (1400, True)])
    async def test_redirects_leave_no_room_for_an_answer_in_records_too_small(self, dns, tmp_path, record_size, read):
        """
        Three redirects, each to a host of its own, so each a TLS connection with a full
        handshake, then 10 MiB in records of 520 bytes: 22 bytes of framing each, where the
        allowance grows by 8. Before, the room the redirects' handshakes left unused let it
        through. In records of 1,400 bytes the same chain is read.
        """
        hosts = ["shop.example", "www.shop.example", "a.shop.example", "b.shop.example"]
        certificate = make_certificate(tmp_path, *hosts)
        for host in hosts:
            dns.answers(host, ["127.0.0.1"])
        document = json.dumps("x" * (safe_fetch.DEFAULT_MAX_BYTES - 1024)).encode()
        next_hop = {
            "/h0": ("www.shop.example", "/h1"),
            "/h1": ("a.shop.example", "/h2"),
            "/h2": ("b.shop.example", "/p"),
        }

        async def respond(send, request):
            if request["path"] in next_hop:
                host, path = next_hop[request["path"]]
                port = request["headers"]["host"].rsplit(":", 1)[1]
                await send(response(b"302 Found", b"", f"Location: https://{host}:{port}{path}".encode()))
                return
            reply = response(b"200 OK", document, b"Content-Type: application/json")
            for start in range(0, len(reply), record_size * 64):
                for piece in range(start, min(start + record_size * 64, len(reply)), record_size):
                    await send(reply[piece : piece + record_size], drain=False)  # one record each
                await send(b"")

        async with tls_store(certificate, respond) as (port, seen):
            with trusting(certificate[0]), loopback_is_public():
                if read:
                    data = await safe_fetch.fetch_json(f"https://shop.example:{port}/h0", deadline=60)
                    assert len(data) == len(document) - 2
                else:
                    with pytest.raises(safe_fetch.ResponseRefusedError, match="TLS data that is no part of the answer"):
                        await safe_fetch.fetch_json(f"https://shop.example:{port}/h0", deadline=60)

        assert seen["sni"] == hosts
        assert [request["path"] for request in seen["requests"]] == ["/h0", "/h1", "/h2", "/p"]


# ═════════════════════════════════════════════════════════════════════════════
# How often the remote makes the loop read
# ═════════════════════════════════════════════════════════════════════════════


class PacedStore:
    """
    A store on 127.0.0.1 without TLS, in a thread of its own, that answers with a body of
    `body_size` bytes sent `piece` bytes at a time, `interval` seconds apart, each write a
    TCP segment of its own, until it is all sent or the client hangs up. The head goes
    with the first piece: no read brings less than a piece, whatever the bound on their
    average (MIN_AVERAGE_PIECE_BYTES) makes of a piece that size.
    """

    def __init__(self, body_size: int, piece: int, interval: float):
        self.body = bytes(range(256)) * (body_size // 256) + b"x" * (body_size % 256)
        self.piece, self.interval = piece, interval
        self.writes = 0
        self.last_write = 0.0
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(10)
        self.port = self._listener.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._listener.close()
        self._thread.join(10)

    def _serve(self) -> None:
        try:
            connection, _ = self._listener.accept()
        except OSError:
            return
        with connection:
            connection.settimeout(10)
            connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                request = b""
                while b"\r\n\r\n" not in request:
                    data = connection.recv(65536)
                    if not data:
                        return
                    request += data
                head = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(self.body)
                for start in range(0, len(self.body), self.piece):
                    connection.sendall((head if start == 0 else b"") + self.body[start : start + self.piece])
                    self.writes += 1
                    self.last_write = time.monotonic()
                    time.sleep(self.interval)
            except OSError:
                pass  # the client hung up


class TestHowOftenTheLoopReads:
    """
    A bound on the average size of the reads says nothing of how often they come: a
    plain-HTTP store pacing 512-byte writes made every socket read bring one, 17,000 to
    20,000 reads and 4.3 to 4.7 s of loop CPU in a fetch. Past MAX_SMALL_PIECES socket
    reads, a read that brought less than SMALL_READ_BYTES is followed by a pause of
    SMALL_READ_PAUSE_SECONDS.
    """

    @pytest.mark.asyncio
    async def test_past_the_free_reads_a_small_socket_read_is_followed_by_a_pause(self):
        free = safe_fetch.MAX_SMALL_PIECES
        small, large = safe_fetch.SMALL_READ_BYTES - 1, safe_fetch.SMALL_READ_BYTES
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        connection = FakePlainConnection(*[b"x" * 512] * free, b"x" * small, b"x" * large, b"x" * 512)
        await budget.trace("connection.connect_tcp.complete", {"return_value": connection})
        pauses = []

        async def pausing(delay):
            pauses.append(delay)

        with patch.object(safe_fetch.asyncio, "sleep", side_effect=pausing):
            for _ in range(free):
                await connection.read(65536)
            assert pauses == []  # as small as they like, as fast as they come
            await connection.read(65536)
            assert pauses == [safe_fetch.SMALL_READ_PAUSE_SECONDS]
            await connection.read(65536)  # a large read: none
            await connection.read(65536)
            assert pauses == [safe_fetch.SMALL_READ_PAUSE_SECONDS] * 2

    @pytest.mark.asyncio
    async def test_the_pause_is_made_once_a_read_at_the_socket_only(self):
        """Without TLS, httpcore's read() is the socket's receive(): one pause, not two."""
        free = safe_fetch.MAX_SMALL_PIECES
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        connection = FakePlainConnection(*[b"x" * 512] * (free + 10))
        await budget.trace("connection.connect_tcp.complete", {"return_value": connection})
        pauses = []

        async def pausing(delay):
            pauses.append(delay)

        with patch.object(safe_fetch.asyncio, "sleep", side_effect=pausing):
            for _ in range(free + 10):
                await connection.read(65536)

        assert pauses == [safe_fetch.SMALL_READ_PAUSE_SECONDS] * 10

    @pytest.mark.asyncio
    async def test_a_store_that_trickles_small_writes_wakes_the_loop_a_bounded_number_of_times(self, dns, socket_reads):
        dns.answers("shop.example", ["127.0.0.1"])
        deadline = 3.0
        store = PacedStore(safe_fetch.DEFAULT_MAX_BYTES, piece=512, interval=0.001)  # never done within the deadline
        try:
            with loopback_is_public():
                with pytest.raises(safe_fetch.FetchTimeoutError):
                    await safe_fetch.fetch(f"http://shop.example:{store.port}/products.json", deadline=deadline)
        finally:
            store.close()

        # Past the free reads, a read brought either less than SMALL_READ_BYTES, and a pause
        # followed it, or at least that much (when the loop was held up longer than a pause).
        # So, however busy the machine: at most this many. Before, one a write or two:
        # thousands.
        small_reads = deadline / safe_fetch.SMALL_READ_PAUSE_SECONDS + 1
        large_reads = sum(socket_reads) / safe_fetch.SMALL_READ_BYTES
        bound = safe_fetch.MAX_SMALL_PIECES + small_reads + large_reads
        assert len(socket_reads) <= bound, (len(socket_reads), bound, store.writes)

    @pytest.mark.asyncio
    async def test_a_store_sending_small_pieces_is_read_as_fast_as_it_sends(self, dns, socket_reads):
        """One TCP segment a millisecond (1.4 MB/s): what arrives during a pause is taken by the next read."""
        dns.answers("shop.example", ["127.0.0.1"])
        store = PacedStore(2 * 1024 * 1024, piece=1400, interval=0.001)
        try:
            with loopback_is_public():
                result = await safe_fetch.fetch(f"http://shop.example:{store.port}/catalogue", deadline=60)
            done = time.monotonic()
        finally:
            store.close()

        assert result.content == store.body
        assert done - store.last_write < 0.25  # read as soon as it was sent
        assert len(socket_reads) < store.writes, (len(socket_reads), store.writes)  # in larger reads than it sent
