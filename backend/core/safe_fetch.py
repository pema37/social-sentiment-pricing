# backend/core/safe_fetch.py
"""
One guarded way to send an HTTP request to a URL that a user, a prospect or a remote
host can influence: a store's address, a redirect target, a webhook, a competitor's page.

For every hop of a request:

  * The URL must be http(s), urllib and httpx must find the same host in it, and that
    host must be an IP literal or a plain ASCII name. An internationalised name is
    converted ONCE, exactly as httpx converts it ("münchen-shop.de" becomes
    "xn--mnchen-shop-thb.de"), and that one spelling is what is looked up, judged and
    sent (core.url_validation.ascii_host). A caller may also restrict the hosts.
  * The host is looked up once, on threads kept for lookups (a slow lookup cannot starve
    the event loop's default pool; a caller whose host names a stranger chooses gives its
    fetches a LookupPool of their own), and the hop is refused unless the lookup succeeds
    and EVERY address it returns is public (core.url_validation). A lookup that fails,
    raises, times out, answers nothing or answers too many addresses is a refusal.
  * The connection is made to one of exactly those addresses: the request is sent to
    the IP literal, with the name in the Host header and in TLS SNI, and the server's
    certificate is verified against the name. Nothing resolves the name a second time,
    so there is no second answer for a DNS server to change.
  * A redirect's Location is checked before httpx reads it (httpx reads it even when it
    does not follow it): its size, how much of it is not ASCII, and the size of the host
    it names, since converting a long host name costs seconds on the event loop, and so
    does urllib's parsing of a long non-ASCII one. A URL that is requested may hold a
    little more that is not ASCII (MAX_NON_ASCII_IN_URL), and is refused before urllib
    parses it when it holds more.

Around that, for fetch() and fetch_json(): redirects are followed by hand (GET only),
every hop checked as above and resolved against the URL that was requested; caller
headers come from an allow-list and stay with the caller's origin; one deadline covers
everything, DNS and the wait for a turn included; the body is streamed and capped,
identity encoding only; how finely the remote cuts up its answer, how often it makes the
event loop read, what it sends before the response headers and what TLS carries that is
no part of the answer are bounded; a JSON body must be UTF-8;
TLS 1.2 DHE and CBC suites and renegotiation are not offered; no cookie the remote sets
is parsed or sent back (see IgnoredCookies), and FetchResult.text() decodes only with
codecs whose cost is linear. Every failure is a SafeFetchError whose message is fixed
here: no URL, no caller input, no remote text.

Moved here from services/prospect_audit_service.py (prospect audit hardening, round 1),
which is now one caller among several.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import functools
import http.cookiejar
import ipaddress
import json
import re
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from encodings.aliases import aliases as codec_aliases
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from core import url_validation

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Mapping

    from core.url_validation import IPAddress

__all__ = [
    "ALLOWED_REQUEST_HEADERS",
    "DEFAULT_DEADLINE_SECONDS",
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_JSON_TOKENS",
    "DEFAULT_MAX_REDIRECTS",
    "DEFAULT_USER_AGENT",
    "CheckedUrl",
    "FetchFailedError",
    "FetchResult",
    "FetchSlots",
    "FetchTimeoutError",
    "HTTPStatusError",
    "IgnoredCookies",
    "LookupPool",
    "PinnedTransport",
    "ResponseRefusedError",
    "SafeFetchError",
    "UnresolvableHostError",
    "UnsafeUrlError",
    "check_url",
    "fetch",
    "fetch_json",
    "parse_json",
]

# ── Limits ───────────────────────────────────────────────────────────────────

DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # body of a 2xx answer
DEFAULT_DEADLINE_SECONDS = 20.0  # whole fetch: DNS, waiting for a turn, every hop, the body
DEFAULT_MAX_REDIRECTS = 3  # GET; a POST is never redirected
SOCKET_TIMEOUT_SECONDS = 15.0  # httpx's own timeout is per socket operation; the deadline bounds a fetch
LOOKUP_TIMEOUT_SECONDS = 10.0  # one DNS lookup (also the bound for PinnedTransport used on its own)
LOOKUP_THREADS = 4  # the shared lookup pool's threads (callers without a LookupPool of their own)
MAX_CONNECT_ATTEMPTS = 3  # checked addresses tried, IPv4 first, while no TCP connection is made
# A redirect's Location longer than this is refused unread by httpx. Stores redirect to
# URLs of a few hundred characters.
MAX_LOCATION_LENGTH = 8 * 1024
# Characters that are not ASCII a redirect's Location, and a URL that is requested, may
# hold. urllib (urljoin, urlsplit) normalises every non-ASCII host part it parses (NFKC),
# and NFKC puts a run of combining marks in order with an insertion sort, in time quadratic
# in the run's length: a store answering with Locations whose userinfo was 8,160 marks that
# stand for two each once decomposed (U+0344, U+0F75) held the event loop 6 to 7 s per
# request through the prospect audit, three parses per redirect. The count is over the
# whole string: urllib and httpx do not always find the same userinfo in it.
# A Location a server sends is percent-encoded, or names an internationalised host (253
# characters at most): 256 is ample, and parsing costs under a millisecond however costly
# the characters (measured).
MAX_NON_ASCII_IN_LOCATION = 256
# A URL a caller hands over (a page, a webhook) may be typed as a browser shows it, a
# non-Latin path included: see url_validation.MAX_NON_ASCII_IN_URL (1024). At that bound,
# of the costliest characters there are, all in the host part, a parse takes about 12 ms and
# a fetch through three redirects 0.14 s of event-loop CPU (measured, Python 3.13).
MAX_NON_ASCII_IN_URL = url_validation.MAX_NON_ASCII_IN_URL
# Everything read from the socket for one fetch, all hops: the body with its chunk framing
# and TLS records, headers, handshakes. Default: the body cap plus this.
WIRE_BYTES_OVER_THE_BODY = 2 * 1024 * 1024
# Bytes and seconds are not all the remote decides: it also decides how its answer is cut
# up, and every piece costs CPU on the event loop however little it carries. One-byte HTTP
# chunks, or an endless run of interim "100 Continue" responses, kept the loop busy for a
# whole deadline with a few megabytes of traffic. So the cutting-up is bounded as well.
# Bytes handed to the HTTP parser, all hops together, while a response's status line and
# headers are awaited. A real head is a few KiB; the read that completes it can bring up
# to 64 KiB of body with it.
MAX_HEAD_BYTES = 256 * 1024
MAX_SMALL_PIECES = 256  # socket reads, or pieces of body, that may each be as small as they like ...
MIN_AVERAGE_PIECE_BYTES = 512  # ... after which they must have carried this much each, on average
# An average says nothing of how often the loop is woken. A plain-HTTP store that paced its
# answer in 512-byte writes, so that every socket read brought one, cost 17,000 to 20,000
# reads and 4.3 to 4.7 s of loop CPU in a fetch (measured). So, past MAX_SMALL_PIECES socket
# reads, a read that brought less than SMALL_READ_BYTES is followed by a pause of
# SMALL_READ_PAUSE_SECONDS, during which the kernel keeps what arrives: about a hundred small
# reads a second at most (that store: 2,200 reads, 1.0 s, in the same time). A store whose
# data comes faster than that is read as fast as before, in larger reads.
SMALL_READ_BYTES = 8 * 1024
SMALL_READ_PAUSE_SECONDS = 0.01
# TLS reads from the socket what never becomes part of the answer: the handshake, record
# framing, and post-handshake messages (TLS 1.3 session tickets and KeyUpdates, TLS 1.2
# HelloRequests). OpenSSL processes each such message on the event loop and sets no limit
# on how many a server may send: a flood of them cost 8 to 14 s of loop CPU per fetch, and
# the fetch often still succeeded. What the socket brings beyond the application data may
# be, for the whole fetch:
#   MAX_TLS_OVERHEAD_BYTES: what has been read and not yet decrypted (one 64 KiB read,
#       and the start of a record of up to 16 KiB still incomplete), and a few session
#       tickets;
#   plus, for every TLS connection the fetch opens (every hop of a redirect chain opens
#       one, as httpx closes a connection whose answer is not read), what its own handshake
#       read, up to TLS_HANDSHAKE_ALLOWANCE_BYTES: certificate chain included (chains of
#       shared-hosting certificates naming hundreds of hosts reach 40 KB). While a handshake
#       runs, it has TLS_HANDSHAKE_ALLOWANCE_BYTES of room. Room it did not use is not kept
#       for later: when it was, three redirects whose handshakes read 2 KB each left more
#       than 180 KiB of extra room to the final answer, enough for 10 MiB in 520-byte
#       records (2 to 3 s of loop CPU, measured). Nor are records the server sent on the
#       heels of its handshake, which the TLS layer read with it and had not processed:
#       counted as the handshake's, answers sent with each Finished brought that room back;
#   plus 1/TLS_OVERHEAD_SHARE of the application data: the framing of each record (22 to
#       29 bytes on records of 1,400 bytes or more).
# A flood is refused once it has crossed that: 650,000 session tickets, 100,000 KeyUpdates
# or 2.9 million HelloRequests on one connection cost 0.20 to 0.34 s of loop CPU (measured).
MAX_TLS_OVERHEAD_BYTES = 128 * 1024
TLS_HANDSHAKE_ALLOWANCE_BYTES = 64 * 1024
TLS_OVERHEAD_SHARE = 64
# Parsing JSON costs about 0.1 microsecond per value in CPython's C parser, which holds the
# GIL from start to end: a worker thread does not free the event loop meanwhile (measured:
# 10 MiB of "[]," stalled the loop 0.7 s inline and 0.7 s from a thread). What bounds the
# stall is the number of values, once the text is decoded: a JSON body is UTF-8 (RFC 8259,
# section 8.1), decoded strictly before it is parsed, and refused at its first byte that is
# not. (json.loads, handed bytes, also takes UTF-16 and UTF-32, and decodes all three with an
# error handler that runs once for every lone surrogate: 10 MiB of them, no value at all,
# held the loop 1 to 3 s.) Shopify answers measure 0.02 to 0.12 values per byte (1.2 million
# for a 9.7 MB catalogue of 250 products with 250 variants each); floods of tiny values
# reach 0.67.
DEFAULT_MAX_JSON_TOKENS = 2_000_000
JSON_INLINE_BYTES = 256 * 1024  # smaller documents are parsed on the spot
MAX_HEADER_VALUE_LENGTH = 8 * 1024

DEFAULT_USER_AGENT = "ActualPrice/1.0 (+https://getactualprice.com)"
# Request headers a caller may set. Each is sent to the caller's own origin only: on a
# redirect to another origin, the request carries only the fetch's own headers
# (User-Agent from `user_agent`, Accept-Encoding: identity). Host, Authorization, framing
# (Content-Length, Transfer-Encoding, Connection) and Accept-Encoding are not caller
# business. X-SSP-* are the webhook signature headers.
ALLOWED_REQUEST_HEADERS = frozenset(
    {
        "accept",
        "accept-language",
        "cache-control",
        "content-type",
        "cookie",
        "if-modified-since",
        "if-none-match",
        "pragma",
        "referer",
        "x-ssp-signature",
        "x-ssp-timestamp",
    }
)
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_DEFAULT_PORTS = {"http": 80, "https": 443}


# ── Errors ───────────────────────────────────────────────────────────────────


class SafeFetchError(Exception):
    """
    Base of everything fetch(), fetch_json(), parse_json(), check_url() and
    PinnedTransport raise when a fetch does not produce an answer.

    `category` is a fixed word and str(error) a fixed sentence written in this module:
    neither ever holds text from the URL, the caller or the remote host, so both may be
    logged, stored or shown as they are. When another exception caused this one, it is
    __cause__; ITS text may come from the remote host (quote it with !r in a log line,
    never show it to anyone).
    """

    category = "failed"


class UnsafeUrlError(SafeFetchError):
    """
    Nothing was sent to this hop: not http(s), malformed (more than MAX_NON_ASCII_IN_URL
    characters that are not ASCII included), a host that is not plain or that urllib and
    httpx read differently, a host outside the caller's list, a host with an address that
    is not public, or with more addresses than are checked
    (url_validation.MAX_HOST_ADDRESSES). Raised for the first hop and for any redirect.
    """

    category = "unsafe_url"


class UnresolvableHostError(UnsafeUrlError):
    """The hop's host name gave no address to judge: the lookup failed, raised, timed out or answered nothing."""

    category = "unresolvable_host"


class ResponseRefusedError(SafeFetchError):
    """
    What the remote sent broke a bound and was not read further: too large, compressed,
    cut into too many small pieces, too much before the headers or of TLS that is no part
    of the answer, a redirect without a Location, with a Location httpx should not read
    (see PinnedTransport) or more redirects than allowed, or a body that is not usable
    JSON (fetch_json / parse_json; one that is not UTF-8 included).
    """

    category = "refused_response"


class FetchTimeoutError(SafeFetchError):
    """The deadline passed (DNS, waiting for a turn, connecting, reading: all of it counts), or a socket operation timed out."""

    category = "timeout"


class FetchFailedError(SafeFetchError):
    """The request failed on the way: no connection, TLS failure (a certificate not valid for the host included), connection dropped, protocol error."""

    category = "connection_failed"


class HTTPStatusError(SafeFetchError):
    """fetch_json() only: the final answer was not 2xx (the body was not read). The status is in `status_code`."""

    category = "http_status"

    def __init__(self, status_code: int) -> None:
        super().__init__("the remote host answered with an error status")
        self.status_code = status_code


# ── Results ──────────────────────────────────────────────────────────────────

# The character sets FetchResult.text() decodes with: the ones web pages are written in,
# each in a codec whose cost stays linear in the length of the body however hostile its
# bytes (measured, of the bytes each codec handles worst: at most 0.2 s for 10 MiB, the
# default byte cap, but for GB18030, whose decoder looks a four-byte sequence up one range
# of its table at a time: 0.4 s for 10 MiB of the last). Whatever else an answer names is
# read as UTF-8, and no codec the remote names is ever looked up: some cost far more
# (punycode decodes in time quadratic in the length, an hour of CPU for 10 MiB; UTF-16 and
# UTF-32 call an error handler for every bad unit, 0.5 s for 4 MiB), some raise (idna,
# undefined), some are no text codecs at all (base64, rot13).
# Decoded by Python as they are, undecodable bytes replaced:
_REPLACING_CODECS = frozenset(
    {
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
)
# Single-byte sets, decoded through a table of the 256 characters their bytes stand for,
# U+FFFD for a byte a set leaves undefined. Python's own decoding calls an error handler
# for each such byte: 4 MiB of them cost 1 s.
_SINGLE_BYTE_CODECS = frozenset(
    {
        "cp866",
        "cp874",
        "cp1250",
        "cp1251",
        "cp1252",
        "cp1253",
        "cp1254",
        "cp1255",
        "cp1256",
        "cp1257",
        "cp1258",
        "iso8859_2",
        "iso8859_3",
        "iso8859_4",
        "iso8859_5",
        "iso8859_6",
        "iso8859_7",
        "iso8859_8",
        "iso8859_9",
        "iso8859_10",
        "iso8859_11",
        "iso8859_13",
        "iso8859_14",
        "iso8859_15",
        "iso8859_16",
        "koi8_r",
        "koi8_u",
        "mac_roman",
        "tis_620",
    }
)
_TEXT_CODECS = _REPLACING_CODECS | _SINGLE_BYTE_CODECS
# Every name Python knows these codecs by ("ISO-8859-1", "windows-1252", "Shift_JIS",
# "utf8"...), normalized as _codec_name() normalizes a name, to the codec.
_TEXT_CODEC_NAMES = {name: codec for name, codec in codec_aliases.items() if codec in _TEXT_CODECS} | {
    codec: codec for codec in _TEXT_CODECS
}
# The charset parameter of a Content-Type, looked for in its first KiB only. email.message
# parses parameters in time quadratic in the header's length (93 KiB of quoted ";" took 7 s).
_CHARSET_PARAMETER = re.compile(r"""(?:^|;)\s*charset\s*=\s*["']?([A-Za-z0-9._:-]{1,40})""", re.IGNORECASE)
_CHARSET_HEAD = 1024
_NOT_A_NAME_CHARACTER = re.compile(r"[^a-z0-9]+")


def _codec_name(content_type: str) -> str:
    """The codec FetchResult.text() decodes with for this Content-Type: the one its charset names if listed above, else UTF-8."""
    match = _CHARSET_PARAMETER.search(content_type, 0, _CHARSET_HEAD)
    if match is None:
        return "utf_8"
    name = _NOT_A_NAME_CHARACTER.sub("_", match.group(1).lower())  # "ISO-8859-1" is "iso_8859_1"
    return _TEXT_CODEC_NAMES.get(name, "utf_8")


@functools.cache
def _decoding_table(codec: str) -> str:
    """The 256 characters the bytes 0 to 255 stand for in single-byte `codec`, U+FFFD for each it leaves undefined."""
    return bytes(range(256)).decode(codec, errors="replace")


# A body is decoded this many bytes at a time, each piece in one call that holds the GIL:
# 9 ms at most (GB18030, as above), where the whole body would be one call of up to 0.4 s
# that every other thread, the event loop among them, would wait out.
_DECODE_PIECE_BYTES = 256 * 1024


def _decoded(content: bytes, codec: str) -> str:
    """`content` decoded with `codec`, _DECODE_PIECE_BYTES at a time: the text it is decoded into whole."""
    starts = range(0, len(content), _DECODE_PIECE_BYTES)
    if codec in _SINGLE_BYTE_CODECS:  # a character for each byte, so each piece decodes alone
        table = _decoding_table(codec)  # no byte is left undefined
        return "".join(
            codecs.charmap_decode(content[start : start + _DECODE_PIECE_BYTES], "strict", table)[0] for start in starts
        )
    # A sequence cut by the end of a piece is kept for the next; one cut by the end of the body is replaced.
    decoder = codecs.getincrementaldecoder(codec)(errors="replace")
    text = [decoder.decode(content[start : start + _DECODE_PIECE_BYTES]) for start in starts]
    text.append(decoder.decode(b"", final=True))
    return "".join(text)


@dataclass(frozen=True)
class FetchResult:
    """
    The final answer of fetch().

    status_code: of the final hop (after any redirects followed).
    url: the URL of the final hop, its host in the ASCII spelling that was requested.
    headers: the final answer's headers, less any Set-Cookie2 (see PinnedTransport).
        Remote text: never echo them.
    content: the body of a 2xx answer, at most max_bytes. b"" for any other status: such a
        body is not read.
    """

    status_code: int
    url: str
    headers: httpx.Headers
    content: bytes

    def text(self) -> str:
        """
        The body as text, undecodable bytes replaced, in linear time whatever the remote
        sent: decoded in the character set the Content-Type's charset names if it is one
        that web pages are written in (UTF-8, ASCII, the ISO 8859 and Windows sets, KOI8,
        Shift_JIS, EUC-JP, EUC-KR, GB2312, GBK, GB18030, Big5 and some more: the list is
        _TEXT_CODECS), else in UTF-8; a quarter of a MiB at a time (_DECODE_PIECE_BYTES), so
        that no call holds the GIL for long. A large body is best decoded off the event loop.
        """
        return _decoded(self.content, _codec_name(self.headers.get("content-type", "")))


@dataclass(frozen=True)
class CheckedUrl:
    """
    check_url()'s answer for one URL.

    url: the URL with its host in its one ASCII spelling (fragment dropped).
    host: that spelling.
    addresses: every address the host resolved to, each of them public.
    """

    url: str
    host: str
    addresses: tuple[IPAddress, ...]


# ── Taking turns ─────────────────────────────────────────────────────────────


class FetchSlots:
    """
    At most `limit` fetches at a time in each event loop (the API has one). A fetch
    given these slots waits for one before it looks anything up, inside its own deadline.
    """

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("a fetch needs at least one slot")
        self.limit = limit
        self._loop: asyncio.AbstractEventLoop | None = None
        self._semaphore: asyncio.Semaphore | None = None

    def get(self) -> asyncio.Semaphore:
        # An asyncio.Semaphore belongs to the loop it first had to wait in, so one made at
        # import time would fail in the next loop (every test, every TestClient request).
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._loop is not loop:
            self._loop, self._semaphore = loop, asyncio.Semaphore(self.limit)
        return self._semaphore


# ── One hop: which URL, which host ───────────────────────────────────────────


@dataclass(frozen=True)
class _Hop:
    url: str  # the URL that is requested: the host in its ASCII spelling, no fragment
    host: str
    origin: tuple[str, str, int]


def _hop(url: str) -> _Hop:
    """
    The URL as it will be requested, or UnsafeUrlError. No I/O.

    urllib and httpx must find the same host in `url` (IP literals compared as
    addresses). Before the 2025 fix to urlsplit(), "http://127.0.0.1[v1.x].attacker.example/"
    was host "v1.x" to urllib and host "127.0.0.1%5Bv1.x%5D.attacker.example" to httpx.
    The host must have a plain ASCII spelling (url_validation.ascii_host), which then
    replaces it in the URL: httpx is handed nothing it would convert again. And before
    urllib parses anything, the URL may hold at most MAX_NON_ASCII_IN_URL characters that
    are not ASCII (urllib normalises a non-ASCII host part in quadratic time).
    """
    if url_validation.non_ascii_characters(url) > MAX_NON_ASCII_IN_URL:
        raise UnsafeUrlError("the URL is malformed")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:  # e.g. "https://[" or a port that is not a number
        raise UnsafeUrlError("the URL is malformed") from None
    if parts.scheme not in _DEFAULT_PORTS:
        raise UnsafeUrlError("only http and https URLs are fetched")
    if not host:
        raise UnsafeUrlError("the URL has no host")
    spelling = url_validation.ascii_host(host)
    if spelling is None:
        raise UnsafeUrlError("unsupported host name")
    contacted = url_validation.client_host(url)
    if contacted is None:
        raise UnsafeUrlError("the URL is malformed")
    if not url_validation.same_host(spelling, contacted):
        raise UnsafeUrlError("host name is read differently by the HTTP client")
    netloc = f"[{spelling}]" if ":" in spelling else spelling
    if port is not None:
        netloc = f"{netloc}:{port}"
    userinfo, at, _ = parts.netloc.rpartition("@")
    if at:
        netloc = f"{userinfo}@{netloc}"
    return _Hop(
        url=urlunsplit((parts.scheme, netloc, parts.path, parts.query, "")),
        host=spelling,
        origin=(parts.scheme, spelling, port if port is not None else _DEFAULT_PORTS[parts.scheme]),
    )


def _host_set(hosts: Collection[str] | None) -> frozenset[str] | None:
    if hosts is None:
        return None
    if isinstance(hosts, str):
        raise TypeError("allowed_hosts is a collection of host names, not one string")
    return frozenset(_bare(host.lower()) for host in hosts)


def _bare(host: str) -> str:
    return host[:-1] if host.endswith(".") else host


def _require_allowed(host: str, allowed_hosts: frozenset[str] | None) -> None:
    if allowed_hosts is not None and _bare(host) not in allowed_hosts:
        raise UnsafeUrlError("the host is not one these requests may go to")


# ── DNS: once, off the loop, fail closed ─────────────────────────────────────


class LookupPool:
    """
    Threads that run the DNS lookups of the fetches given this pool.

    A blocked getaddrinfo() cannot be cancelled: when a lookup takes longer than its time
    limit, the fetch gives up but the thread stays busy until the system resolver gives
    up (with an authoritative server that never answers, tens of seconds). Whoever
    chooses the host names a caller looks up can keep that caller's pool busy: give a
    caller whose names come from strangers (an unauthenticated endpoint) a pool of its
    own, so that it cannot hold the threads other callers' lookups need. A lookup waits
    for a free thread inside its time limit. Threads are started on first use.
    """

    def __init__(self, threads: int, name: str) -> None:
        if threads < 1:
            raise ValueError("a lookup pool needs at least one thread")
        self.threads = threads
        self.name = name
        self._executor: ThreadPoolExecutor | None = None
        self._lock = threading.Lock()

    def executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=self.threads, thread_name_prefix=self.name)
            return self._executor


# Used by every fetch, check and PinnedTransport not given a LookupPool of its own.
SHARED_LOOKUPS = LookupPool(LOOKUP_THREADS, "safe-fetch-dns")


async def _public_addresses(host: str, lookup_timeout: float, lookups: LookupPool | None) -> tuple[IPAddress, ...]:
    """Every address of `host` (one lookup, or none for an IP literal), all public, or UnsafeUrlError."""
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        addresses: tuple[IPAddress, ...] = (literal,)
    else:
        executor = (lookups if lookups is not None else SHARED_LOOKUPS).executor()
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout(lookup_timeout):
                addresses = await loop.run_in_executor(executor, url_validation.resolve_host, host)
        except url_validation.TooManyAddressesError as exc:
            raise UnsafeUrlError("the host name has more addresses than are checked") from exc
        except url_validation.HostLookupError as exc:
            raise UnresolvableHostError("the host name could not be resolved") from exc
        except TimeoutError as exc:
            raise UnresolvableHostError("the host name could not be resolved in time") from exc
    if not all(url_validation.is_public_address(address) for address in addresses):
        raise UnsafeUrlError("the host is not a public internet address")
    return addresses


async def check_url(
    url: str,
    *,
    allowed_hosts: Collection[str] | None = None,
    lookup_timeout: float = LOOKUP_TIMEOUT_SECONDS,
    lookups: LookupPool | None = None,
) -> CheckedUrl:
    """
    Everything fetch() checks before it connects to `url`, without sending anything: for
    a URL about to be stored. Raises UnsafeUrlError (UnresolvableHostError for a name
    without addresses). Only the request that is sent through fetch() or PinnedTransport
    is pinned to what was checked: a check now says nothing about a lookup later.
    """
    hop = _hop(url)
    _require_allowed(hop.host, _host_set(allowed_hosts))
    addresses = await _public_addresses(hop.host, lookup_timeout, lookups)
    return CheckedUrl(url=hop.url, host=hop.host, addresses=addresses)


# ── TLS ──────────────────────────────────────────────────────────────────────

_per_thread = threading.local()


def _new_tls_context() -> ssl.SSLContext:
    """
    httpx's own TLS settings, less three things only a hostile or outdated server needs.

    Two let the server decide how much work the client does, on the event loop, during a
    handshake. In a TLS 1.2 DHE handshake the server picks the modulus, and OpenSSL
    computes with whatever it is sent, prime or not, up to 10,000 bits: one such handshake
    cost the client 1.6 s of CPU (measured), and a fetch can make four. And a TLS 1.2
    server may ask for a new handshake as often as it likes. ECDHE uses a curve from the
    client's own short list instead; TLS 1.3 offers only named groups and has no
    renegotiation, so its settings are left as they are.

    The third: TLS 1.2 suites that are not AEAD (CBC with an HMAC). Their records carry up
    to 77 bytes of framing where AES-GCM carries 29, more than the bound on what TLS may
    read beyond the answer allows for small records: a store sending its catalogue in
    1,400-byte CBC records was refused from 2 MB on (measured). Every server that speaks
    TLS 1.2 has offered AES-GCM since OpenSSL 1.0.1; Mozilla's "intermediate" profile
    offers nothing else. Certificates are verified as httpx verifies them: CERT_REQUIRED,
    against the host name.
    """
    context = httpx.create_ssl_context()  # the trust store and options httpx would use
    context.set_ciphers(
        ":".join(
            cipher["name"]
            for cipher in context.get_ciphers()
            if cipher["protocol"] != "TLSv1.3" and cipher["kea"] != "kx-dhe" and cipher["aead"]
        )
    )
    context.options |= ssl.OP_NO_RENEGOTIATION
    return context


def _tls_context() -> ssl.SSLContext:
    """
    One context per thread, built on first use: building one costs about 50 ms of CPU
    (it loads the CA bundle), on the event loop, and a refused URL never needs one.
    Per thread because httpcore sets ALPN on the context for every connection.
    """
    context = getattr(_per_thread, "tls_context", None)
    if context is None:
        context = _per_thread.tls_context = _new_tls_context()
    return context


# ── How much the remote may make the client read ─────────────────────────────


def _too_fragmented(pieces: int, total_bytes: int) -> bool:
    return pieces > MAX_SMALL_PIECES and total_bytes < pieces * MIN_AVERAGE_PIECE_BYTES


class _ReadCount:
    """The reads made at one layer of the connection, and what they brought."""

    def __init__(self) -> None:
        self.reads = 0
        self.bytes = 0

    def add(self, count: int) -> None:
        self.reads += 1
        self.bytes += count
        if _too_fragmented(self.reads, self.bytes):
            raise ResponseRefusedError("response arrives in too many small reads")


def _undecrypted(stream: object) -> int:
    """
    What the TLS layer under httpcore's `stream` has read from the socket and not processed
    yet: anyio's TLSStream reads into an ssl.MemoryBIO, from which OpenSSL takes a record
    at a time. Those attributes are httpcore's and anyio's own: if they ever go, this is 0
    (records sent on the heels of a handshake are then taken for part of it, up to
    TLS_HANDSHAKE_ALLOWANCE_BYTES), and the test that looks for them fails.
    """
    read_bio = getattr(getattr(stream, "_stream", None), "_read_bio", None)
    return read_bio.pending if isinstance(read_bio, ssl.MemoryBIO) else 0


class _WireBudget:
    """
    What one fetch may read from the network, however the remote frames it.

    httpx hands over a response once its status line and headers are complete, and a body
    in the pieces HTTP framing makes of it. Whatever arrives before that (interim 1xx
    responses, a header sent a byte at a time, chunk-size lines) is parsed inside httpcore,
    on the event loop, where the fetch cannot see it. This sits on the connection's read()
    and counts there.

    Over TLS there is a layer below that one: the handshake, and every encrypted record,
    is read from the socket by the TLS code, and a record sent a byte at a time costs a
    wake-up of the loop per byte without httpcore reading anything. Those reads are
    counted as well, and so is what they bring that never becomes application data. Each
    handshake is allowed for by what it read itself (see MAX_TLS_OVERHEAD_BYTES): room one
    connection did not use is not left to another.

    Every socket read wakes the loop, however little it brings: past MAX_SMALL_PIECES of
    them, a small one is followed by a pause (see SMALL_READ_BYTES).
    """

    def __init__(self, max_wire_bytes: int) -> None:
        self.awaiting_head = False
        self._max_wire_bytes = max_wire_bytes
        self._head_bytes = 0
        # The TLS handshakes under way (one at a time in a fetch): for each, the bytes read
        # from the socket when it started. And what those that ended read, each counted up
        # to TLS_HANDSHAKE_ALLOWANCE_BYTES.
        self._handshakes: list[int] = []
        self._handshake_bytes = 0
        self._parsed = _ReadCount()  # what httpcore parses: read from the socket, or decrypted by TLS
        self._from_socket = _ReadCount()  # what is read from the socket itself

    def spend(self, count: int) -> None:
        self._parsed.add(count)
        if self.awaiting_head:
            self._head_bytes += count
            if self._head_bytes > MAX_HEAD_BYTES:
                raise ResponseRefusedError("too much data before the response headers")

    def _spend_from_socket(self, count: int) -> None:
        self._from_socket.add(count)
        if self._from_socket.bytes > self._max_wire_bytes:
            raise ResponseRefusedError("too much data from the remote host")
        # Without TLS both layers see the same bytes. With it, the difference is the
        # handshakes, record framing and post-handshake messages, plus whatever the TLS
        # layer has read and not yet handed on (one 64 KiB read, and the start of a record
        # still incomplete). See MAX_TLS_OVERHEAD_BYTES.
        no_part_of_the_answer = self._from_socket.bytes - self._parsed.bytes
        allowance = (
            MAX_TLS_OVERHEAD_BYTES
            + self._handshake_bytes
            + len(self._handshakes) * TLS_HANDSHAKE_ALLOWANCE_BYTES
            + self._parsed.bytes // TLS_OVERHEAD_SHARE
        )
        if no_part_of_the_answer > allowance:
            raise ResponseRefusedError("too much TLS data that is no part of the answer")

    async def _pause_after(self, count: int) -> None:
        """After a socket read that brought `count` bytes: see SMALL_READ_BYTES."""
        if self._from_socket.reads > MAX_SMALL_PIECES and count < SMALL_READ_BYTES:
            await asyncio.sleep(SMALL_READ_PAUSE_SECONDS)

    @staticmethod
    def _count_calls(
        stream: object,
        method: str,
        count: Callable[[int], None],
        pause: Callable[[int], Awaitable[None]] | None = None,
    ) -> None:
        read = getattr(stream, method)

        async def counted_read(*args: Any, **kwargs: Any) -> bytes:
            data = await read(*args, **kwargs)
            count(len(data))
            if pause is not None:
                await pause(len(data))
            return data

        setattr(stream, method, counted_read)

    async def trace(self, event_name: str, info: dict) -> None:
        """httpcore's "trace" request extension: called at every step of a request."""
        if event_name == "connection.start_tls.started":
            self._handshakes.append(self._from_socket.bytes)  # a handshake to come: room for it
        elif event_name in ("connection.start_tls.complete", "connection.start_tls.failed") and self._handshakes:
            # What this handshake read, less the records the server sent on its heels that the
            # TLS layer read with it and has not processed: those are the answer's, or no part
            # of anything.
            read = self._from_socket.bytes - self._handshakes.pop() - _undecrypted(info.get("return_value"))
            self._handshake_bytes += min(max(read, 0), TLS_HANDSHAKE_ALLOWANCE_BYTES)
        # The two steps that produce the stream httpcore reads from: a new TCP connection,
        # and that connection once TLS is established on it.
        if event_name in ("connection.connect_tcp.complete", "connection.start_tls.complete"):
            self._count_calls(info["return_value"], "read", self.spend)
        if event_name == "connection.connect_tcp.complete":
            # TLS does not read through httpcore's stream but from the socket stream inside
            # it. That attribute is httpcore's own: if it ever goes, the tests that send a
            # TLS handshake and a TLS record a byte at a time fail.
            socket_stream = getattr(info["return_value"], "_stream", None)
            if socket_stream is not None:
                self._count_calls(socket_stream, "receive", self._spend_from_socket, pause=self._pause_after)


# ── The transport that connects only where it checked ────────────────────────


def _wire_transport(verify: ssl.SSLContext) -> httpx.AsyncBaseTransport:
    """What carries a pinned request: httpx's own transport, without proxies or anything else from the environment."""
    return httpx.AsyncHTTPTransport(verify=verify, trust_env=False)


def _connection_order(addresses: tuple[IPAddress, ...]) -> list[IPAddress]:
    """
    The checked addresses to connect to: an IPv4-mapped one as its IPv4 address, each
    once, IPv4 before IPv6, a few at most. Linear in the number of addresses.
    """
    targets: dict[IPAddress, None] = {}  # insertion-ordered: the resolver's order
    for address in addresses:
        target = address.ipv4_mapped if address.version == 6 and address.ipv4_mapped is not None else address
        targets[target] = None
    ordered = sorted(targets, key=lambda target: target.version)  # stable: the resolver's order within a family
    return ordered[:MAX_CONNECT_ATTEMPTS]


def _readable_location(request_url: httpx.URL, location: str) -> bool:
    """
    Whether httpx may be handed this Location of a 301/302/303/307/308 answer to a
    request for `request_url`. httpx reads the Location of every such answer, followed or
    not, and converts the host it names with the idna package on the event loop, in time
    quadratic in a label's length: a hostile store's 15 KB host name held the loop for
    17 s (idna 3.11, the release requirements-lock.txt pins). So, first and in linear
    time: the Location must be at most MAX_LOCATION_LENGTH characters, hold at most
    MAX_NON_ASCII_IN_LOCATION that are not ASCII (fetch() hands it to urllib, which
    normalises a non-ASCII host part in quadratic time) and name no host too long to be a
    host name (url_validation.fits_in_a_host_name). Then, now cheaply, httpx must be able
    to read it, decode both hosts it compares, and encode the host and port it names as
    the Host header of the redirect it builds: where it cannot, it raises an exception of
    the idna package, or a bare UnicodeEncodeError (an IPv6 zone that is not ASCII,
    "http://[::1%25é]/", decodes and does not encode), neither of them an httpx error.
    A Location with a scheme and no host ("https:/next") httpx completes with the
    requested host, and raises InvalidURL where that makes no URL ("http:127.0.0.1/", a
    path that does not begin with "/"): a caller's own client got a bare InvalidURL, and
    fetch() took it for a failed connection.
    """
    if len(location) > MAX_LOCATION_LENGTH:
        return False
    if url_validation.non_ascii_characters(location) > MAX_NON_ASCII_IN_LOCATION:
        return False
    host = url_validation.host_before_conversion(location)
    if host is not None and not url_validation.fits_in_a_host_name(host):
        return False
    try:
        parsed = httpx.URL(location)
        if parsed.scheme and not parsed.host:  # as httpx's _redirect_url does (encode/httpx#771)
            parsed = parsed.copy_with(host=request_url.host)
        _ = parsed.host, parsed.netloc, request_url.host  # what httpx computes next (_redirect_headers)
    except (httpx.InvalidURL, UnicodeError):
        return False
    return True


class IgnoredCookies(http.cookiejar.CookieJar):
    """
    A cookie jar that takes no cookie from any answer, for an httpx client:
        httpx.AsyncClient(transport=PinnedTransport(), cookies=IgnoredCookies(), ...)

    An httpx client hands every answer it gets to its cookie jar, on the event loop:
    redirects, errors, answers to a POST. http.cookiejar is old, slow Python code, and
    reads whatever a remote sends: a Set-Cookie2 header that comes with a Set-Cookie one
    is parsed in time quadratic in its length, whatever the policy (three answers with a
    96 KB one held the loop 8 s). fetch() and fetch_json() use this jar: a cookie a
    remote sets is neither parsed nor sent back, on a redirect or ever. A caller's own
    Cookie header is sent all the same (to the caller's origin only). Give it to a
    client of your own that has no use for the remote's cookies, too.
    """

    def extract_cookies(self, response: Any, request: Any) -> None:
        return None


class _Attempt:
    """One connection attempt: notes whether TCP got through, and passes every step on to the request's own trace."""

    def __init__(self, outer_trace: Callable[[str, dict], Any] | None) -> None:
        self.connected = False
        self._outer_trace = outer_trace

    async def trace(self, event_name: str, info: dict) -> None:
        if event_name == "connection.connect_tcp.complete":
            self.connected = True
        if self._outer_trace is not None:
            await self._outer_trace(event_name, info)


class PinnedTransport(httpx.AsyncBaseTransport):
    """
    An httpx transport that sends each request only to an address it has just checked.

    For every request: the URL must be http(s) with a plain host (IP literal or ASCII
    name; httpx has already converted an internationalised one), on `allowed_hosts` if
    given; the host is looked up once on `lookups` (default: the shared pool; at most
    `lookup_timeout` seconds) and refused unless every address is public; then the
    request goes to one of those addresses (IPv4 first; the next one only if no TCP
    connection could be made) with the host's name in the Host header and in TLS SNI, and
    the certificate verified against that name (a trailing dot dropped for SNI and the
    certificate, as browsers do), with `verify` or the module's TLS settings (no TLS 1.2
    DHE or CBC, no renegotiation). Connections are kept per host name, never shared
    between names.

    A 301/302/303/307/308 answer whose Location httpx should not read (over
    MAX_LOCATION_LENGTH, holding more than MAX_NON_ASCII_IN_LOCATION characters that are
    not ASCII, naming a host too long to be a host name, or one httpx cannot read, decode
    or encode) is closed and refused with ResponseRefusedError before httpx sees it:
    httpx reads the Location of every such answer, even with follow_redirects off. And no
    answer leaves here with a Set-Cookie2 header (an obsolete form of cookie, see
    IgnoredCookies), so that the client's cookie jar never parses one; Set-Cookie headers
    are passed on.

    Refusals raise UnsafeUrlError (UnresolvableHostError for a name without addresses)
    from the client call, before anything is sent, or ResponseRefusedError as above.
    Transport failures are httpx's own exceptions, as with any transport. Environment
    proxies do not apply: httpx uses them only for clients without a transport of their
    own.

    For a caller with its own client (several methods, its own credentials, retries):
        httpx.AsyncClient(transport=PinnedTransport(), timeout=..., cookies=IgnoredCookies())
    (the jar if the remote's cookies are of no use to it). Redirects followed by that
    client go through here too, each hop checked; but its headers follow them, so keep
    follow_redirects off when they carry credentials. Check a URL with check_url() before
    a client is handed it: httpx converts the host of the URL it is given before any
    transport sees it.
    """

    def __init__(
        self,
        *,
        allowed_hosts: Collection[str] | None = None,
        verify: ssl.SSLContext | None = None,
        lookup_timeout: float = LOOKUP_TIMEOUT_SECONDS,
        lookups: LookupPool | None = None,
    ) -> None:
        if verify is not None and (
            not isinstance(verify, ssl.SSLContext)
            or verify.verify_mode != ssl.CERT_REQUIRED
            or not verify.check_hostname
        ):
            raise ValueError("PinnedTransport verifies certificates against the host name: give it a context that does")
        self._allowed_hosts = _host_set(allowed_hosts)
        self._verify = verify
        self._lookup_timeout = lookup_timeout
        self._lookups = lookups
        self._wires: dict[str, httpx.AsyncBaseTransport] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.scheme not in _DEFAULT_PORTS:
            raise UnsafeUrlError("only http and https URLs are fetched")
        host = request.url.raw_host.decode("ascii")  # httpx's ASCII spelling: an IDN is already in its xn-- form
        if not host or not url_validation.is_plain_host(host):
            raise UnsafeUrlError("unsupported host name")
        _require_allowed(host, self._allowed_hosts)
        addresses = await _public_addresses(host, self._lookup_timeout, self._lookups)
        response = await self._send_to(request, host, addresses)
        fields = response.headers.raw
        if any(name.lower() == b"set-cookie2" for name, _ in fields):
            # Every one of them, in any case, in one pass: httpx deletes them one list index at
            # a time, at a cost of (Set-Cookie2 fields) x (fields after them).
            kept = [(name, value) for name, value in fields if name.lower() != b"set-cookie2"]
            response.headers = httpx.Headers(kept)
        redirect = response.status_code in REDIRECT_STATUSES and "location" in response.headers
        if redirect and not _readable_location(request.url, response.headers["location"]):
            await response.aclose()
            raise ResponseRefusedError("redirect to a URL that is not followed")
        return response

    async def _send_to(self, request: httpx.Request, host: str, addresses: tuple[IPAddress, ...]) -> httpx.Response:
        wire = self._wires.get(host)
        if wire is None:
            wire = self._wires[host] = _wire_transport(self._verify if self._verify is not None else _tls_context())
        headers = httpx.Headers(request.headers)
        headers["Host"] = request.url.netloc.decode("ascii")  # the name (and port), whatever the caller set
        server_name = _bare(host)  # "shop.example." is shop.example to its certificate
        last_error: httpx.TransportError | None = None
        for address in _connection_order(addresses):
            attempt = _Attempt(request.extensions.get("trace"))
            pinned = httpx.Request(
                request.method,
                request.url.copy_with(host=str(address)),
                headers=headers,
                stream=request.stream,
                extensions={**request.extensions, "sni_hostname": server_name, "trace": attempt.trace},
            )
            try:
                return await wire.handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                if attempt.connected:  # TCP got through and TLS failed: another address changes nothing
                    raise
                last_error = exc
        assert last_error is not None  # every host has at least one address
        raise last_error

    async def aclose(self) -> None:
        wires, self._wires = list(self._wires.values()), {}
        for wire in wires:
            await wire.aclose()


# ── fetch(), fetch_json() ────────────────────────────────────────────────────


def _checked_header_value(value: object) -> str:
    if not isinstance(value, str) or not value.isascii() or not value.isprintable():
        raise ValueError("a request header value must be printable ASCII")
    if len(value) > MAX_HEADER_VALUE_LENGTH:
        raise ValueError("a request header value is too long")
    return value


def _caller_headers(headers: Mapping[str, str] | None) -> dict[str, str] | None:
    if not headers:
        return None
    checked = {}
    for name, value in headers.items():
        if not isinstance(name, str) or name.lower() not in ALLOWED_REQUEST_HEADERS:
            raise ValueError("a request header outside safe_fetch.ALLOWED_REQUEST_HEADERS was given")
        checked[name] = _checked_header_value(value)
    return checked


def _decode_json(content: bytes, max_tokens: int) -> Any:
    # Every value but the first follows a ",", ":" or "[", and every object starts with "{":
    # counting those bytes (inside strings too) is an upper bound on what parsing creates.
    # In UTF-8 none of them is ever part of a character that is not ASCII.
    tokens = content.count(b",") + content.count(b":") + content.count(b"[") + content.count(b"{")
    if tokens > max_tokens:
        raise ResponseRefusedError("the JSON document holds too many values")
    try:
        # Decoded strictly, so that no error handler ever runs (json.loads would pick UTF-16
        # or UTF-32 from the first bytes, and decode with one call of "surrogatepass" for
        # every lone surrogate): the decoding stops at the first byte that is not UTF-8. A
        # leading BOM is allowed, as json.loads allows it.
        return json.loads(content.decode("utf-8-sig"))
    except (ValueError, RecursionError) as exc:  # not UTF-8 (UnicodeDecodeError), not JSON, nested too deeply
        raise ResponseRefusedError("the response is not valid JSON") from exc


async def parse_json(content: bytes, *, max_tokens: int = DEFAULT_MAX_JSON_TOKENS) -> Any:
    """
    `content` parsed as JSON, or ResponseRefusedError. The body must be UTF-8 (RFC 8259,
    section 8.1; a leading BOM is ignored): UTF-16 and UTF-32 bodies, and bytes that are
    not UTF-8 (surrogates encoded as if they were characters included), are refused as not
    valid JSON, at the first byte that is not UTF-8. Refused unread when it could hold more
    than `max_tokens` values (an upper bound counted from its bytes), which, with that, is
    what bounds the time the parse holds the event loop. Documents over JSON_INLINE_BYTES
    are parsed in a worker thread; under CPython's GIL that does not let the event loop run
    meanwhile (the C parser never releases it), the value bound does.
    """
    if len(content) <= JSON_INLINE_BYTES:
        return _decode_json(content, max_tokens)
    return await asyncio.to_thread(_decode_json, content, max_tokens)


async def _read_body(response: httpx.Response, max_bytes: int) -> bytes:
    # Asked for with "Accept-Encoding: identity", so that the byte cap is a real cap: a
    # compressed body can inflate a thousandfold inside a single chunk.
    if response.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
        raise ResponseRefusedError("compressed response refused")
    body = bytearray()
    pieces = 0
    async for chunk in response.aiter_bytes():
        pieces += 1
        body += chunk
        if len(body) > max_bytes:
            raise ResponseRefusedError("response body too large")
        if _too_fragmented(pieces, len(body)):
            raise ResponseRefusedError("response body arrives in too many small pieces")
    return bytes(body)


async def _hops(
    client: httpx.AsyncClient,
    url: str,
    *,
    method: str,
    headers: dict[str, str] | None,
    content: bytes | None,
    max_bytes: int,
    max_redirects: int,
    budget: _WireBudget,
    json_tokens: int | None,
) -> Any:
    first_origin = None
    for _hop_number in range(max_redirects + 1):
        hop = _hop(url)
        if first_origin is None:
            first_origin = hop.origin
        budget.awaiting_head = True
        async with client.stream(
            method,
            hop.url,
            headers=headers if hop.origin == first_origin else None,  # caller headers stay with the caller's origin
            content=content,
            extensions={"trace": budget.trace},
        ) as response:
            budget.awaiting_head = False
            if max_redirects and response.status_code in REDIRECT_STATUSES:
                location = response.headers.get("location")
                if not location:
                    raise ResponseRefusedError("redirect without a Location header")
                try:
                    url = urljoin(hop.url, location)  # against the URL requested, never the address connected to
                except ValueError:  # e.g. "http://a]b/": httpx reads it, urllib refuses it
                    raise UnsafeUrlError("the URL is malformed") from None
                continue  # its body is not read
            if not 200 <= response.status_code < 300:
                if json_tokens is not None:
                    raise HTTPStatusError(response.status_code)
                return FetchResult(response.status_code, hop.url, response.headers, b"")
            result = FetchResult(response.status_code, hop.url, response.headers, await _read_body(response, max_bytes))
        if json_tokens is not None:
            return await parse_json(result.content, max_tokens=json_tokens)
        return result
    raise ResponseRefusedError(f"more than {max_redirects} redirects")


async def _fetch(
    url: str,
    *,
    method: str,
    headers: Mapping[str, str] | None,
    content: bytes | None,
    user_agent: str,
    max_bytes: int,
    deadline: float,
    max_redirects: int | None,
    allowed_hosts: Collection[str] | None,
    slots: FetchSlots | None,
    lookups: LookupPool | None,
    max_wire_bytes: int | None,
    json_tokens: int | None,
) -> Any:
    method = method.upper()
    if method not in ("GET", "POST"):
        raise ValueError("method must be GET or POST")
    if method == "GET" and content is not None:
        raise ValueError("a GET request has no body")
    if max_redirects is None:
        max_redirects = 0 if method == "POST" else DEFAULT_MAX_REDIRECTS
    if max_redirects < 0 or (method == "POST" and max_redirects):
        raise ValueError("max_redirects must be 0 or more, and 0 for a POST")
    if deadline is None or not deadline > 0 or max_bytes is None or not max_bytes > 0:
        raise ValueError("a fetch needs a deadline and a byte cap, both above 0")
    caller_headers = _caller_headers(headers)
    own_headers = {"User-Agent": _checked_header_value(user_agent), "Accept-Encoding": "identity"}
    transport = PinnedTransport(allowed_hosts=allowed_hosts, lookups=lookups)
    budget = _WireBudget(max_bytes + WIRE_BYTES_OVER_THE_BODY if max_wire_bytes is None else max_wire_bytes)
    turn = slots.get() if slots is not None else contextlib.nullcontext()
    try:
        # The deadline first: waiting for a turn is part of it.
        async with (
            asyncio.timeout(deadline),
            turn,
            httpx.AsyncClient(
                transport=transport,
                follow_redirects=False,
                timeout=SOCKET_TIMEOUT_SECONDS,
                headers=own_headers,
                cookies=IgnoredCookies(),
                trust_env=False,
            ) as client,
        ):
            return await _hops(
                client,
                url,
                method=method,
                headers=caller_headers,
                content=content,
                max_bytes=max_bytes,
                max_redirects=max_redirects,
                budget=budget,
                json_tokens=json_tokens,
            )
    except SafeFetchError:
        raise
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise FetchTimeoutError("the remote host did not answer in time") from exc
    # OSError: ssl.SSLError surfaces as it is. UnicodeError: the idna package's IDNAError,
    # which httpx lets out when it cannot decode a host, or the UnicodeEncodeError when it
    # cannot encode one (PinnedTransport and _hop refuse the cases known to cause them first).
    except (httpx.HTTPError, httpx.InvalidURL, OSError, UnicodeError) as exc:
        raise FetchFailedError("the request to the remote host failed") from exc


async def fetch(
    url: str,
    *,
    method: str = "GET",
    headers: Mapping[str, str] | None = None,
    content: bytes | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
    max_bytes: int = DEFAULT_MAX_BYTES,
    deadline: float = DEFAULT_DEADLINE_SECONDS,
    max_redirects: int | None = None,
    allowed_hosts: Collection[str] | None = None,
    slots: FetchSlots | None = None,
    max_wire_bytes: int | None = None,
    lookups: LookupPool | None = None,
) -> FetchResult:
    """
    Send one GET or POST to `url` the guarded way (see the module docstring), and return
    the final answer. `url` may hold at most MAX_NON_ASCII_IN_URL characters that are not
    ASCII (a merchant's non-Latin path or host fits several times over).

    method: "GET" or "POST". content: the body of a POST (bytes; set Content-Type in
        headers). A GET has none.
    headers: names from ALLOWED_REQUEST_HEADERS only (ValueError otherwise), printable
        ASCII values of at most MAX_HEADER_VALUE_LENGTH. Sent to the first hop and to
        redirects within the same origin (scheme, host, port); a redirect to another
        origin gets none of them. No cookie the remote sets is sent back (IgnoredCookies):
        a Cookie header is only ever the caller's. Credentials in the URL
        ("https://user:password@host/") are sent as HTTP Basic credentials to that hop, and
        to a redirect whose Location names no host (urljoin keeps them only then).
    user_agent: sent on every hop. A fixed identification chosen in code, not user text.
    max_bytes: cap on the body of a 2xx answer.
    deadline: seconds for everything, DNS and waiting for a slot included.
    max_redirects: GET: redirects (301/302/303/307/308) followed, each hop checked anew;
        one more is a ResponseRefusedError. 0: a 3xx is returned as the answer. Default
        DEFAULT_MAX_REDIRECTS for a GET and 0 for a POST, which is never redirected.
    allowed_hosts: if given, every hop's host must be one of these names (exact, any case).
    slots: a FetchSlots shared by the caller's fetches, to limit how many run at once.
    max_wire_bytes: cap on everything read from the network (default max_bytes plus
        WIRE_BYTES_OVER_THE_BODY).
    lookups: the LookupPool whose threads look the hosts up (default: the shared one).
        A caller whose URLs come from strangers should give its fetches one of their own.

    Returns a FetchResult for any final status; only a 2xx body is read. Raises
    SafeFetchError (see its subclasses) for everything else; ValueError for arguments a
    caller should not pass.
    """
    return await _fetch(
        url,
        method=method,
        headers=headers,
        content=content,
        user_agent=user_agent,
        max_bytes=max_bytes,
        deadline=deadline,
        max_redirects=max_redirects,
        allowed_hosts=allowed_hosts,
        slots=slots,
        lookups=lookups,
        max_wire_bytes=max_wire_bytes,
        json_tokens=None,
    )


async def fetch_json(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    user_agent: str = DEFAULT_USER_AGENT,
    max_bytes: int = DEFAULT_MAX_BYTES,
    deadline: float = DEFAULT_DEADLINE_SECONDS,
    max_redirects: int | None = None,
    allowed_hosts: Collection[str] | None = None,
    slots: FetchSlots | None = None,
    max_wire_bytes: int | None = None,
    max_json_tokens: int = DEFAULT_MAX_JSON_TOKENS,
    lookups: LookupPool | None = None,
) -> Any:
    """
    GET `url` as fetch() does and return its body parsed as JSON (any JSON value: check
    its type). A final answer that is not 2xx raises HTTPStatusError, unread; a body that
    is not usable JSON raises ResponseRefusedError (see parse_json): it must be UTF-8, and
    UTF-16 or UTF-32 bodies are refused. The parse happens inside the deadline and inside
    the caller's slot.
    """
    return await _fetch(
        url,
        method="GET",
        headers=headers,
        content=None,
        user_agent=user_agent,
        max_bytes=max_bytes,
        deadline=deadline,
        max_redirects=max_redirects,
        allowed_hosts=allowed_hosts,
        slots=slots,
        lookups=lookups,
        max_wire_bytes=max_wire_bytes,
        json_tokens=max_json_tokens,
    )
