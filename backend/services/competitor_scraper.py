# backend/services/competitor_scraper.py

"""
Competitor Price Scraping Service

This service handles fetching competitor prices from their websites.
In Phase 2, we implement a basic HTTP scraper with CSS selector support.
Future phases will add:
- Headless browser support (Playwright/Selenium) for JS-rendered pages
- API integrations for partners
- Proxy rotation for rate limiting
- ML-based price extraction

PATCHED (2025-01-07): Added price anomaly detection to prevent obviously
wrong prices from being saved. Uses ratio-based validation that works for
any product regardless of price range.

SECURITY (2026-12-01): the page is fetched with core.safe_fetch, the guarded fetch for
URLs a user chooses (any registered user can store a competitor URL, and the site at
that URL may be their own). Before: only the first URL was checked, the client resolved
the name again and followed up to 20 redirects unchecked, carried the user's configured
headers (anything at all) to every hop, read the whole body with gzip allowed, and the
error text of any exception went back to the caller and into competitors.last_error.
Now:
  * every hop is checked and connected to the address that was checked (one lookup,
    public addresses only, a name that does not resolve is refused), at most
    MAX_REDIRECTS redirects, one deadline for all attempts, identity encoding, the body
    capped at MAX_PAGE_BYTES;
  * configured headers are limited to CONFIGURABLE_HEADERS and sent only to the origin
    of the stored URL (safe_fetch drops them on a redirect to another origin);
  * failures are reported with the fixed messages below (ScrapeError), never with
    exception or remote text.
And what the remote sends is read at a bounded cost, off the event loop:
  * the page is decoded (a quarter of a MiB at a time: see safe_fetch.FetchResult.text)
    and parsed on threads of this module's own (at most PAGE_READER_THREADS at a time),
    with a parser and tree that are linear in the page (see _LinearHTMLParser and
    _LinearSoup: the stock html.parser and Beautiful Soup take time quadratic in hostile
    pages: 256 KiB took 17 s, 16 KiB of unterminated start tags 15 s, and a page 4,000
    elements deep with 16,000 comments after them 2.5 s), and a page with more elements,
    attributes, characters of tag and attribute names (or of names not all ASCII), class
    words, parser events, references in start tags or characters of end tags than a
    product page has, or with a tag longer than one, is refused; html.parser's regular
    expression for the end of a tag is shown no more of the page than a tag may hold (it
    is one call that holds the GIL: 1.5 s for a 4 MiB tag); the end of the page is read
    by the rules of the html.parser that has CPython's fix (on a Python without it, an end
    tag cut short inside quotes, '</script a="x>', is text, as that parser reads it in
    mid-page); the content of a <meta> that names the page's charset is kept as it is
    (Beautiful Soup's builder would search it with a pattern quadratic in its newlines:
    see _LinearTreeBuilder);
  * CSS selectors with combinators, the common ones and the configured ones, are matched in
    one pass over the page (see _first_match: soupsieve before 4.0 takes time quadratic in
    the depth of the page for one descendant combinator and cubic for two, 95 s for 500
    nested elements); what the common selectors match is found in one pass for all of them
    (see _CommonMatches); and a configured selector is used only in that form and within
    bounds on its length, compounds, type selectors, #id, .class and [attribute] selectors
    and the attribute values it compares whatever their case, without the attribute
    selectors soupsieve matches by trying every position of a value, and written plainly
    (soupsieve before 4.0 reads some other selectors in time exponential in them,
    "\\31" * 20 + "\\35" for more than an hour: see _plainly_written), whichever soupsieve
    is installed (see _select and _check_configured: one that cannot be applied is refused
    before the page is fetched). Within all the limits, a page costs at most about 4.3 s of
    CPU to decode, read and take apart (see MAX_PAGE_BYTES), no step holds the GIL for more
    than about an eighth of a second (a fifth of one with an html.parser without CPython's
    fix; see MAX_TAG_CHARACTERS), and the tree is taken apart on the reader's thread once
    read (see take_apart). The event loop waits longer than that for its turns: up to about
    1.2 s at a time while two of the costliest pages were read (see PAGE_READER_THREADS);
  * a price is read in time linear in its text (services/price_text.py; the old patterns
    took 9 s for 800 digits and 74 s for 1,600 on the event loop), in the first characters
    of a text only, and a number longer than a price is not a price.

FIX (2026-12-21, BUG-624, BUG-626): the price read was often not the page's. "29,99 €" was read
as 2999 and "1 299,00 kr" as 1 (now services/price_text.py reads every price). A WooCommerce
product on sale got its crossed-out price: the page writes that one first, and its JSON-LD, a
"@graph", was not read. A data-price in cents, as many Shopify themes have it, was read as dollars.

FIX (2026-12-31, BUG-1172): the first price read from a page was stored whatever it was. The check against
our own price was there, but no caller said that price, and it had no lower bound: "from 0.99 a month" on the
page of a product at 40.00 became its competitor's price, and recommendations went by it. And "$5.99 shipping",
taken for the price by a search, kept the page's own price of 39.00 away.

FIX (2027-01-01, BUG-1117): on a page of Amazon's for a product that it did not sell, the first price of the page was
taken, another product's: a camera got 1.39 instead of none. Only the product's own price counts there now.
"""

import asyncio
import collections
import functools
import json
import logging
import re
import threading
import traceback
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import NamedTuple
from urllib.parse import parse_qsl, urlsplit

import soupsieve
from bs4 import BeautifulSoup, NavigableString, ParserRejectedMarkup, Tag
from bs4.builder._htmlparser import BeautifulSoupHTMLParser, HTMLParserTreeBuilder

from core import safe_fetch
from models.competitor import Competitor
from models.competitor_price_history import CompetitorPriceHistory
from models.competitor_product import CompetitorProduct
from services.price_text import (
    amount_text,
    can_be_compared,
    country_paying_in,
    currency_code,
    currency_in_label,
    price_in_data,
    price_in_label,
)

logger = logging.getLogger(__name__)

# ── Limits ───────────────────────────────────────────────────────────────────

# The body of a product page, uncompressed (it is fetched with identity encoding). Store
# themes (Shopify, WooCommerce) serve 0.1 to 0.5 MB of HTML for a product; the large
# retailers' pages carry their app state inline and run to 1 to 2 MB. 4 MiB leaves room
# above the largest; what a page costs to read is bounded by the limits below, not by its
# bytes (a 2 MB inline script is one parser event).
MAX_PAGE_BYTES = 4 * 1024 * 1024
# What reading a page costs grows with what is in it: about 40 microseconds of CPU to parse
# an element, and for each selector tried, a few for each element and one or two for each
# attribute (soupsieve finds an element's id, classes or attribute by walking its
# attributes, and soupsieve before 4.0 lowers every name it compares a character at a time,
# behind a cache of 512 names that a page of distinct names defeats, and copies every class
# list it walks past a word at a time). Product pages have a few thousand elements (the
# heaviest retail pages, about 10,000), with a few parser events (tag, end tag, piece of
# text) and a few attributes each, names of a few characters (a few dozen for the longest
# data- attributes) and, on utility-class (Tailwind) pages, some tens of thousands of class
# words: estimates, as no real page could be measured here. A page beyond any limit below is
# refused: it is not a product page. The costliest pages and configured selectors found within
# all of them together are decoded, read and taken apart in at most about 4.3 s of CPU
# (soupsieve 4.1.4; 4.2 s with 2.8.3): 20,000 elements 20,000 deep, each with a distinct tag
# name of 8 characters (soupsieve 4 lowers those in every pass, to tell a <template>, and
# 2.8.3 every name, behind a cache that distinct names defeat) and two attributes of
# distinct names, 16 KiB of those not all ASCII, 60,000 comments and 100,000 class words;
# then the bytes left in attribute values as long as a tag may be and not all ASCII, which
# the configured selectors search whatever the case: of a character that is not ASCII (one
# byte each in windows-1252), in an element that every common selector picks (4.3 s with
# 4.1.4, 3.8 s with 2.8.3), or after 100,000 references in attribute values, 1 MiB of
# JSON-LD offers and an end tag of 400 KiB (3.8 s with 4.1.4, 4.2 s with 2.8.3). With no
# configuration, 2.3 s at most (either version, and with an html.parser without CPython's
# fix). The limits were 2.5 times higher, and with them such pages took 10.6 s (4.1.4) and
# 23.5 s (2.8.3). A page that is refused costs what was read before what is beyond a limit:
# 1.8 s at most (such a page, then a tag too long), 0.3 s for 4 MiB of "</>". Depth is not
# limited: html.parser nests the elements of a minified page whose optional end tags were
# left out (</li>, </option>, </td>), a 200-row table 600 deep.
MAX_PAGE_ELEMENTS = 20_000
MAX_PAGE_EVENTS = 100_000  # "</>", which html.parser reads and reports to no handler, is one
MAX_PAGE_ATTRIBUTES = 40_000
MAX_PAGE_NAME_CHARACTERS = 400 * 1024  # of tag and attribute names, as html.parser reports them
# Of those, the characters of names that are not all ASCII. soupsieve 4 lowers every name it
# compares, once in each pass over the page (nine at most: four compounds in each configured
# selector, and the common '[itemprop="price"]'), and a name that is not all ASCII a character
# at a time, 0.25 microseconds each: 400 KiB of such names added 1 s of CPU to the costliest
# page, 16 KiB add some 0.03 s. Product pages name their elements and attributes in ASCII.
MAX_PAGE_NON_ASCII_NAME_CHARACTERS = 16 * 1024
# A start or end tag longer than this is refused. html.parser finds where a tag ends with
# one regular expression over the whole tag, an attribute at a time, in one call that
# holds the GIL (the event loop waits at least as long: see PAGE_READER_THREADS): 1.5 s
# for a start tag of 4 MiB that is all one-letter attributes, and 3 s more to go through
# its 2 million attributes before the page was refused for them. A tag of this length
# takes that call 0.1 s (0.18 s with an html.parser without CPython's fix), and such a tag
# has more attributes than a page may. No attribute value is longer than a tag either, so
# no regular expression of soupsieve runs on a longer one. The tags of product pages run
# to a few KB; the longest carry an image or the product's data inline, some 100 KB. The
# longest calls that hold the GIL are html.parser's searches of the rest of the page for
# the end of what a page leaves open, one parser event whatever its length: 0.11 s for a
# <title> followed by 4 MiB of "<", and with an html.parser without CPython's fix, 0.19 s
# for a CDATA section of 4 MiB of "]" (0.1 s for a comment of "-"). soupsieve 4 lowers an
# attribute value it compares whatever the case in one call too (0.08 s for one as long as
# a tag may be, of "€"). Figures for an idle machine; the garbage collector's collections
# of all objects, with the trees of two readers to go through, took up to 0.09 s.
MAX_TAG_CHARACTERS = 512 * 1024
# The "&" of start tags, in all: html.parser decodes the references in every attribute
# value, 3 microseconds each, and a value is one attribute of one element whatever it
# holds (a million "&#9;" in one value, 4 MiB: 2.6 s). Pages that carry JSON in an
# attribute escape its quotes: some tens of thousands of "&quot;" for the largest.
MAX_PAGE_TAG_REFERENCES = 100_000
# The characters of end tags, in all, as written ("</div>" is 6): html.parser with
# CPython's fix reads an end tag with the regular expression of start tags, whatever
# follows its name (one end tag of 4 MiB of one-letter attributes, one parser event: 1 s).
# An end tag is its name; a page of MAX_PAGE_ELEMENTS elements has some 200 KB of them.
MAX_PAGE_END_TAG_CHARACTERS = 400 * 1024
# The words of the attributes Beautiful Soup splits into lists (class on every element, rel
# on <a>, headers on <td>...: its builder's cdata_list_attributes), counted as html.parser
# reports each attribute: soupsieve before 4.0 copies such a list whenever it walks past it,
# and one class attribute of 2.1 million words (4 MiB) took 15 s of CPU to read with the
# configured selectors (soupsieve 2.8.3). 100,000 words cost it about 0.3 s.
MAX_PAGE_LIST_WORDS = 100_000
# The JSON-LD scripts of a page are read up to this many characters in all, and one that
# would go beyond is skipped: json.loads holds the GIL, and so the event loop, for the whole
# parse (0.05 s for 1 MiB of small values), and every offer of a Product is looked at (0.2 s
# for the 75,000 that fit in 1 MiB). Product data is a few KB, with the reviews some 100 KB.
MAX_JSON_LD_CHARS = 1024 * 1024
MAX_REDIRECTS = 5  # http -> https -> www -> a locale path: stores use two or three
# Pages parsed at the same time, each on a thread of its own; more wait their turn. A parse
# runs a step at a time, Python code between calls into C, and the event loop gets turns
# between steps; but it takes the GIL several times a turn, waiting out a step each time,
# and with two readers the GIL often passes from one to the other: the loop waits several
# times as long as the longest step (with workers whose steps took 0.1 s, the loop of a
# stdlib control waited up to 0.56 s). Measured here (Python 3.13, soupsieve 4.1.4, 2 cores
# and 4 threads at a load of 2 to 4, over repeated runs) while the costliest pages were read
# two at a time: waits of up to 1 to 1.2 s, a dozen or more over 0.25 s in half a minute;
# one at a time, up to 0.4 to 0.5 s (0.84 s once); for the reference page of MAX_PAGE_BYTES,
# 0.4 to 0.5 s two at a time and 0.1 to 0.25 s one at a time. Only reading pages in another
# process would keep the loop's turns whatever the page.
PAGE_READER_THREADS = 2
PAGE_READ_SECONDS = 30.0  # waiting for a turn and parsing
SCRAPE_SLOTS = 4  # fetches at the same time in the API process
# A configured CSS selector (price_selector, out_of_stock_selector) longer than this, or
# with more compound selectors, is not used: each compound costs a pass of soupsieve over
# the page (up to about 0.2 s at the limits above). Price selectors have one to four compounds
# (".summary .price ins .amount" is WooCommerce's sale price); 8 were allowed before.
MAX_SELECTOR_LENGTH = 512
MAX_SELECTOR_COMPOUNDS = 4
# Nor one with a type selector longer than this ("span", "price-per-item"): soupsieve before
# 4.0 reads one in time quadratic in its length (see _ATTRIBUTE_OPERATORS), on the event loop
# where a configured selector is checked (see _check_configured): 0.2 to 0.3 ms of CPU for 64
# characters, 9 to 14 ms for 512. Element names have a few characters, custom elements' a few
# dozen at most ("shopify-payment-terms" has 21).
MAX_TYPE_SELECTOR_CHARACTERS = 64
# Nor one with more characters of attribute selectors ("[data-price]", '[itemprop="price"]')
# in all than this ('[data-automation-id="product-price"]' has 36), or with an attribute
# selector that soupsieve matches by trying every position of the attribute's value:
# [x~="..."] whichever soupsieve is installed (0.03 s of CPU for a value as long as a tag
# may be, with soupsieve 4.1.4, and 0.05 s with 2.8.3, on every element that has the
# attribute), and [x*="..."] and [x$="..."] with soupsieve before 4.0, which compares the
# selector's value at every position (0.2 s for such a value; a 4 MiB one, before tags were
# limited, took 1.6 s). Each is one call that holds the GIL, which the event loop waits out
# (see PAGE_READER_THREADS).
# With soupsieve 4, [x*="..."] and [x$="..."] look for the value as a string (0.002 s).
MAX_ATTRIBUTE_SELECTOR_CHARACTERS = 48
# Nor one with more #id, .class and [attribute] selectors in all than this, or with more
# than one #id in a compound selector (an element has one id: "#a#b" matches nothing and
# "#a#a" is "#a"). Each costs a walk through the attributes of every element it is tried
# on (the classes of a compound share one): "#a" * 255 + "#b" took 55 s of CPU on a 4 MiB
# page whose element carried 537,639 attributes (soupsieve 4.1.4), and 49 s on a 1 MiB one
# with 2.8.3. Price selectors typically have one to three; 8 were allowed before.
MAX_SELECTOR_SIMPLE_SELECTORS = 4
MAX_IDS_PER_COMPOUND = 1
# Nor one with more than one attribute selector that compares a value whatever its case:
# with an "i" flag ([x^="..." i]), or on one of the forty-odd attributes HTML compares so
# (type, lang, rel, media, target...) unless with an "s" flag. soupsieve 4 lowers the
# attribute's whole value for each, on every element that has it, a character at a time if
# the value holds anything but ASCII (about 0.1 s for a value as long as a tag may be): with
# four in each of the two configured selectors, the values of a 4 MiB page were lowered 8
# times, 2.4 s of CPU more than its costliest page. soupsieve before 4.0 lowers no value.
MAX_CASE_INSENSITIVE_ATTRIBUTE_SELECTORS = 1
# A price is looked for in the first characters of a text (an element's, an attribute's, a
# JSON value's) and no further: services/price_text.py reads it in one pass that holds the
# GIL, and one element can be what every common selector finds. The text of a whole product
# page is some tens of KB.
MAX_PRICE_TEXT_CHARACTERS = 64 * 1024
LARGEST_PRICE = Decimal("99999999.99")  # NUMERIC(10, 2): competitor_products.current_price
# Request headers a competitor's configuration may set (scraping_config["headers"]), for
# what scraping a product page needs: the language and the cookie that pick the locale,
# currency or region a store prices in (and that get past a consent wall), and the
# content type asked for. User-Agent is the scraper's own; Host, Authorization,
# forwarding, framing and encoding headers are not the configuration's to set.
CONFIGURABLE_HEADERS = frozenset({"accept", "accept-language", "cookie"})

# ── What a failed scrape reports (returned by the route, stored in competitors.last_error) ──

FETCH_FAILED = "Failed to fetch page after retries"
URL_REFUSED = "Failed to fetch page: the URL is not a public http(s) web address"
HOST_UNRESOLVED = "Failed to fetch page: the site's host name could not be resolved"
TIMED_OUT = "Request timeout"
RESPONSE_REFUSED = "Failed to fetch page: the site's answer was refused (too large, compressed or too many redirects)"
CONNECTION_FAILED = "Failed to fetch page: the connection to the site failed"
PAGE_TOO_LARGE = "Failed to read page: it holds more markup than a product page"
PAGE_UNREADABLE = "Failed to read page: it is not readable HTML"
SELECTOR_UNUSABLE = "Failed to read page: a configured CSS selector could not be applied"
NO_PRICE = "Could not extract price from page"
NOT_ON_SALE = "The page names no price: the product is not on sale there now, or not in the country our server is in"
ROBOT_CHECK = "The shop showed a robot check instead of the page"
UNEXPECTED = "Scraping failed: unexpected error"


def http_status_error(status_code: int) -> str:
    return f"HTTP {int(status_code)}"


class ScrapeError(Exception):
    """A scrape that failed for a known reason. str(error) is one of the fixed messages above, never remote text."""


class _PageTooLargeError(Exception):
    """
    The page is beyond a MAX_PAGE_ limit (elements, attributes, characters of names and of
    names not all ASCII, class words, parser events, references in start tags, characters of
    end tags) or holds a tag longer than MAX_TAG_CHARACTERS.
    """


# Fetches and lookups of competitor pages: URLs any registered user chooses.
_SCRAPE_SLOTS = safe_fetch.FetchSlots(SCRAPE_SLOTS)
_SCRAPE_LOOKUPS = safe_fetch.LookupPool(2, "competitor-page-dns")


class _PageReaders:
    """The threads pages are parsed on, started on first use (the event loop gets turns between the steps of a parse: see PAGE_READER_THREADS)."""

    def __init__(self, threads: int) -> None:
        self._threads = threads
        self._executor: ThreadPoolExecutor | None = None
        self._lock = threading.Lock()

    def executor(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._executor is None:
                self._executor = ThreadPoolExecutor(
                    max_workers=self._threads, thread_name_prefix="competitor-page-reader"
                )
            return self._executor


_PAGE_READERS = _PageReaders(PAGE_READER_THREADS)


# ── A parser linear in the page ──────────────────────────────────────────────


class _ClosedEmptyElements:
    """
    Beautiful Soup's record of void elements (<br>, <img>, <input>...) closed without an
    end tag, as a multiset. Beautiful Soup 4.14 keeps a list, appends every such element
    and searches the list on every end tag: time quadratic in the page (a page of <br>
    then end tags took 17 s for 256 KiB). Same answers, in constant time.
    """

    def __init__(self) -> None:
        self._counts: collections.Counter[str] = collections.Counter()

    def append(self, tag: str) -> None:
        self._counts[tag] += 1

    def __contains__(self, tag: object) -> bool:
        return self._counts.get(tag, 0) > 0

    def remove(self, tag: str) -> None:
        if self._counts.get(tag, 0) <= 0:
            raise ValueError("not an element that was closed")
        self._counts[tag] -= 1


@functools.cache
def _end_of_unparsed_text(element: str, escapable: bool) -> re.Pattern[str]:
    """
    Where the text of an element html.parser does not parse (<script>, <style>; <title>
    and <textarea> with the fix, where references are read) may stop, by the fixed
    html.parser's rules: its end tag, even cut short ("</script " at the end of a page).
    Without the fix, html.parser stops there only at a whole end tag ("</script>").
    """
    if element == "plaintext":  # never ends
        return re.compile(r"(?!)")
    end_tag = rf"</{re.escape(element)}(?=[\t\n\r\f />])"
    return re.compile("&|" + end_tag if escapable else end_tag, re.IGNORECASE | re.ASCII)


_START_TAG_OPEN = re.compile(r"<[a-zA-Z]")
_END_TAG_OPEN = re.compile(r"</[a-zA-Z]")
_CHARACTER_REFERENCE_OPEN = re.compile(r"&#(?:[0-9]|[xX][0-9a-fA-F])")
_ENTITY_REFERENCE_OPEN = re.compile(r"&[a-zA-Z]")

# How much of the page html.parser is shown when it looks for the end of a tag: enough for
# nearly every tag, then more, then all a tag may hold (see _LinearHTMLParser._tag_alone).
_TAG_WINDOWS = (2 * 1024, 32 * 1024, MAX_TAG_CHARACTERS)
_BOTH_QUOTES = "\"'"


class _LinearHTMLParser(BeautifulSoupHTMLParser):
    """
    Beautiful Soup's html.parser, in time linear in the page, and refusing pages larger
    than a product page (_PageTooLargeError: more elements, attributes, characters of tag
    and attribute names (of all of them, or of those not all ASCII), words in class and
    other list attributes, parser events, references in start tags or characters of end
    tags than the limits above, or a tag longer than MAX_TAG_CHARACTERS).

    Three fixes. Void elements: see _ClosedEmptyElements. The end of the input, in
    close(): html.parser without CPython's fix (gh-135462, CVE-2025-6069: Python 3.13.0,
    3.11.13 and older) parses whatever follows an unterminated construct ("<a ", "<!--",
    "</a", "<?") again from every "<" in it, each time to the end of the page: 16 KiB of
    "<a " took 15 s, 64 KiB of "<!--" 6 s. close() here applies the fixed html.parser's
    end-of-input rules (Python 3.13.12 and other releases with the fix) in one pass,
    whichever Python runs: the construct the parse stopped at runs to the end of the page.
    Every complete construct before it is parsed by the running html.parser, as before
    (so an html.parser without the fix keeps '</script a="x>' in a script's text, at the
    end of the page as in mid-page). And the end of a tag: html.parser looks for it with
    one regular expression over the whole tag, a call that holds the GIL for as long as
    the tag is (see MAX_TAG_CHARACTERS); here it is shown no more of the page than a tag
    may hold (see _tag_alone), and answers as it does on the whole page.
    """

    def __init__(self, soup, *args, **kwargs) -> None:
        super().__init__(soup, *args, **kwargs)
        self.already_closed_empty_element = _ClosedEmptyElements()
        self._elements = 0
        self._attributes = 0
        self._name_characters = 0
        self._non_ascii_name_characters = 0
        self._list_words = 0
        self._events = 0
        self._tag_references = 0
        self._end_tags = 0
        self._end_tag_characters = 0
        self._quoted: str | None = None  # the text _last_quotes were found in
        self._last_quotes: list[tuple[str, int]] = []
        self._both_quotes_until = -1
        # The attributes Beautiful Soup splits into lists of words: on every element ("*":
        # class, accesskey, dropzone) and on some (rel on <a>, headers on <td>...).
        lists = soup.builder.cdata_list_attributes or {}
        self._lists_everywhere = frozenset(lists.get("*", ()))
        self._lists_on = lists

    def _event(self) -> None:
        self._events += 1
        if self._events > MAX_PAGE_EVENTS:
            raise _PageTooLargeError

    def handle_starttag(self, tag, attrs, handle_empty_element=True) -> None:
        # Counted as html.parser reports them, before Beautiful Soup builds anything; a tag
        # with too many attributes is refused before they are gone through again.
        self._elements += 1
        self._attributes += len(attrs)
        if self._elements > MAX_PAGE_ELEMENTS or self._attributes > MAX_PAGE_ATTRIBUTES:
            raise _PageTooLargeError
        names = [tag, *(name for name, _value in attrs)]
        self._name_characters += sum(map(len, names))
        self._non_ascii_name_characters += sum(len(name) for name in names if not name.isascii())
        lists_here = self._lists_on.get(tag)
        for name, value in attrs:
            if value and (name in self._lists_everywhere or (lists_here and name in lists_here)):
                # The words Beautiful Soup will make of it (its \S+ and str.split() part at
                # the same white space), counted no further than one past what is left.
                left = max(MAX_PAGE_LIST_WORDS - self._list_words, 0)
                self._list_words += len(value.split(None, left))
        if (
            self._name_characters > MAX_PAGE_NAME_CHARACTERS
            or self._non_ascii_name_characters > MAX_PAGE_NON_ASCII_NAME_CHARACTERS
            or self._list_words > MAX_PAGE_LIST_WORDS
        ):
            raise _PageTooLargeError
        self._event()
        super().handle_starttag(tag, attrs, handle_empty_element)

    def _ends_plainly(self, i: int) -> bool:
        """
        Whether the tag at `i` has a ">" within the first of the windows and no quote before
        it: html.parser then reads no further than that ">" (only a quoted value can hold
        one), so it can be asked on the page as it is. Nearly every end tag is such a tag.
        """
        rawdata = self.rawdata
        end = rawdata.find(">", i, i + _TAG_WINDOWS[0])
        return end >= 0 and rawdata.find('"', i, end) < 0 and rawdata.find("'", i, end) < 0

    def _quotes_from(self, start: int) -> str:
        """Which of the two quotes the page holds at `start` or after it."""
        rawdata = self.rawdata
        if rawdata is not self._quoted:  # looked for once in each text html.parser is given
            self._quoted = rawdata
            self._last_quotes = [(quote, rawdata.rfind(quote)) for quote in _BOTH_QUOTES]
            self._both_quotes_until = min(last for _quote, last in self._last_quotes)
        if start <= self._both_quotes_until:
            return _BOTH_QUOTES
        return "".join(quote for quote, last in self._last_quotes if last >= start)

    def _tag_alone(self, stock, i: int, characters: int) -> int:
        """
        What html.parser's `stock` (check_for_whole_start_tag or parse_endtag: where the
        tag at the index given ends, -1 if it has not ended) answers for the tag at `i`
        when shown the next `characters` characters of the page and no more, as an index
        from `i`.

        One thing html.parser reads in a tag depends on what comes after those characters:
        a quoted value still open where they stop is a value if its quote closes further
        on, and is read otherwise if it never does. So after them html.parser is shown the
        quotes that the page holds further on, each once: a value left open then closes,
        or does not, as it does on the whole page. If it closes, the tag goes on past the
        characters shown; if not, html.parser reads on from the same characters as on the
        whole page. An answer within the characters shown is therefore the answer on the
        whole page, and a tag that ends within them on the whole page gets that answer.
        """
        rawdata = self.rawdata
        shown = rawdata[i : i + characters] + self._quotes_from(i + characters)
        self.rawdata = shown
        try:
            return stock(0)
        finally:
            self.rawdata = rawdata

    def check_for_whole_start_tag(self, i: int) -> int:
        """
        Where the start tag at `i` ends (-1: the page ends first), as html.parser finds it,
        without its regular expression running over more than a tag may hold: a start tag
        longer than MAX_TAG_CHARACTERS is refused. Its references are counted here, before
        html.parser decodes them.
        """
        stock = super().check_for_whole_start_tag
        left = len(self.rawdata) - i
        plainly = self._ends_plainly(i)
        for limit in _TAG_WINDOWS:
            if plainly or left <= limit:  # html.parser reads no more than a tag may hold
                end = stock(i)
                break
            # One character more than the tag may have: html.parser also reads the character
            # after the tag's last one, and for a tag of that length it is then the page's.
            end = self._tag_alone(stock, i, limit + 1)
            if 0 < end <= limit:
                end += i
                break
        else:
            raise _PageTooLargeError
        if end > i:
            self._tag_references += self.rawdata.count("&", i, end)
            if self._tag_references > MAX_PAGE_TAG_REFERENCES:
                raise _PageTooLargeError
        return end

    def parse_endtag(self, i: int) -> int:
        """
        html.parser's reading of the end tag at `i` (or of what else "</" starts), without
        its regular expression running over more than a tag may hold: one that has not
        ended after MAX_TAG_CHARACTERS is refused. "</>" is read and reported to no
        handler: it is counted as a parser event here. The characters of end tags are
        counted, as written.
        """
        stock = super().parse_endtag
        events, end_tags = self._events, self._end_tags
        left = len(self.rawdata) - i
        plainly = self._ends_plainly(i)
        for limit in _TAG_WINDOWS:
            if plainly or left <= limit:
                end = stock(i)
                break
            # Whatever html.parser reads here ends at the first ">" it accepts, and it has
            # reported it by now: any answer but "not ended" is the answer on the whole page.
            end = self._tag_alone(stock, i, limit)
            if end >= 0:
                end += i
                break
        else:
            raise _PageTooLargeError
        if end > i:
            if self._events == events:
                self._event()
            elif self._end_tags != end_tags:
                self._end_tag_characters += end - i
                if self._end_tag_characters > MAX_PAGE_END_TAG_CHARACTERS:
                    raise _PageTooLargeError
        return end

    def handle_endtag(self, tag, check_already_closed=True) -> None:
        self._end_tags += 1
        self._event()
        super().handle_endtag(tag, check_already_closed)

    def handle_data(self, data) -> None:  # also every character and entity reference
        self._event()
        super().handle_data(data)

    def handle_comment(self, data) -> None:
        self._event()
        super().handle_comment(data)

    def handle_decl(self, decl) -> None:
        self._event()
        super().handle_decl(decl)

    def unknown_decl(self, data) -> None:
        self._event()
        super().unknown_decl(data)

    def handle_pi(self, data) -> None:
        self._event()
        super().handle_pi(data)

    def close(self) -> None:
        """
        What the parse stopped at (feed() leaves an unterminated construct unparsed), by
        the end-of-input rules of the fixed html.parser: a comment, declaration or
        processing instruction runs to the end of the page, a start or end tag cut short
        is dropped, an element whose text html.parser does not parse (<script>, <style>)
        keeps the rest as its text. Linear: each rule hands over one piece, once, and
        the parse goes on at most once (see below).
        """
        rest, self.rawdata = self.rawdata, ""
        for parsed_on in (False, True):
            if self.cdata_elem is not None:
                # The element's text, up to its end tag cut short at the end of the page (or,
                # in <title> and <textarea> with the fix, a reference). html.parser with the
                # fix stops at such an end tag and leaves it unparsed, so what is left starts
                # with it ('</script a="x>' too: the ">" is inside the quotes) or holds none.
                # html.parser without the fix stops only at a whole end tag ("</script>"), so
                # what is left is the element's whole text: there, an end tag it does not take
                # for one ("</script/>", '</script a="x">') is text, as it reads it in a page
                # that goes on, and only one after the last ">" is cut short by the page's end.
                end = _end_of_unparsed_text(self.cdata_elem, getattr(self, "_escapable", False))
                match = end.search(rest, 0 if self._stops_at_end_tags_cut_short() else rest.rfind(">") + 1)
                if match is None:
                    if rest:
                        self.handle_data(rest)
                    return
                if match.start():
                    self.handle_data(rest[: match.start()])
                    rest = rest[match.start() :]
            if rest.startswith("<"):
                self._markup_at_the_end(rest)
            elif rest.startswith("&"):
                self._reference_at_the_end(rest)
            elif rest and parsed_on:
                self.handle_data(rest)
            elif rest:
                # Only html.parser without the fix stops in mid-page, after an "&#" that is
                # no reference: it parses on once from there in close(), and so does this.
                self.rawdata = rest
                self.goahead(0)
                rest, self.rawdata = self.rawdata, ""
                continue
            return

    def _stops_at_end_tags_cut_short(self) -> bool:
        """
        Whether this html.parser ends the text of the element it is in (self.cdata_elem) at
        an end tag that may yet be cut short ("</script " ...), as html.parser with CPython's
        fix does (Python 3.13.12), rather than only at a whole one ("</script>", 3.13.0).
        """
        return self.interesting.search(f"</{self.cdata_elem} ") is not None

    def _markup_at_the_end(self, rest: str) -> None:
        if _START_TAG_OPEN.match(rest):  # a start tag cut short: dropped
            return
        if rest.startswith("</"):
            if len(rest) == 2:
                self.handle_data(rest)
            elif not _END_TAG_OPEN.match(rest):  # "</" and no letter: a bogus comment
                self.handle_comment(rest[2:])
            # an end tag cut short: dropped
        elif rest.startswith("<!--"):
            end = len(rest)
            for suffix in ("--!", "--", "-"):
                if rest.endswith(suffix, 4):
                    end -= len(suffix)
                    break
            self.handle_comment(rest[4:end])
        elif rest.startswith("<![CDATA[") and getattr(self, "_support_cdata", True):
            self.unknown_decl(rest[3:])
        elif rest[:9].lower() == "<!doctype":
            self.handle_decl(rest[2:])
        elif rest.startswith("<!"):  # a bogus comment
            self.handle_comment(rest[2:])
        elif rest.startswith("<?"):
            self.handle_pi(rest[2:])
        else:  # a "<" alone
            self.handle_data(rest)

    def _reference_at_the_end(self, rest: str) -> None:
        if _CHARACTER_REFERENCE_OPEN.match(rest):  # "&#1...", "&#x1...": the rest is its number
            try:
                self.handle_charref(rest[2:])
            except ValueError:  # not a number after all ("&#38b ..."), or too long for int()
                self.handle_data(rest)
        elif _ENTITY_REFERENCE_OPEN.match(rest):  # "&name": the rest is its name
            self.handle_entityref(rest[1:])
        else:  # "&", "&#", "&#x" alone
            self.handle_data(rest)


class _LinearTreeBuilder(HTMLParserTreeBuilder):
    def feed(self, markup, _parser_class=_LinearHTMLParser) -> None:
        super().feed(markup, _parser_class=_LinearHTMLParser)

    def set_up_substitutions(self, tag: Tag) -> bool:
        """
        Nothing, as Beautiful Soup's base tree builder does. Its HTML builder keeps the
        content of a <meta http-equiv="Content-Type"> as a ContentMetaAttributeValue, for
        writing the page out in another encoding (nothing here writes a page out), and
        making one runs a regular expression with re.M over the whole value: from every
        line start in it, a run of white space to the value's end, in one call that holds
        the GIL. A value of newlines is quadratic, within every limit of the page: 8 KB
        took 0.3 s, 64 KB 22 s.
        """
        return False


class _LinearSoup(BeautifulSoup):
    """
    Beautiful Soup, without a walk it makes for nothing. When it adds a string (text, a
    comment) to the element being parsed and that element already holds something, it
    walks up from it through every element above, for one with a next sibling to link the
    string to (_linkage_fixer, there for tree builders that move what they built). The
    tree is built in document order here: that element and every one above it are still
    open, and none has a next sibling yet, so the walk finds none, in time the depth of
    the page, for every such string. A page 4,000 elements deep, then 16,000 comments,
    took 2.5 s to parse (quadratic: 25,000 deep, then 75,000 comments, 80 s). The string
    is linked as the walk would have linked it: to nothing after it.

    A page that is refused while it is parsed is taken apart as far as it was built (see
    take_apart), and the frames the refusal went through let go of what they hold: Beautiful
    Soup keeps the parser's refusal (ParserRejectedMarkup: an html.parser without CPython's
    fix gives up on "<![x") in a list of the frame its traceback leads back to, a cycle that
    would keep the page, the parser and the frames below until a collection.
    """

    def __init__(self, *args, **kwargs) -> None:
        try:
            super().__init__(*args, **kwargs)
        except BaseException as refusal:
            take_apart(self)
            traceback.clear_frames(refusal.__traceback__)  # all but this one, which runs
            raise

    def _linkage_fixer(self, el: Tag) -> None:
        added = el.contents[-1]
        if el is self.currentTag and added is not el.contents[0] and not isinstance(added, Tag):
            added.next_element = None
            added.next_sibling = None
            return
        super()._linkage_fixer(el)


def parse_page(html: str) -> BeautifulSoup:
    """
    `html` parsed as html.parser parses it, in linear time; _PageTooLargeError beyond the
    page limits. Take the tree apart when done with it (see take_apart).
    """
    return _LinearSoup(html, builder=_LinearTreeBuilder())


def take_apart(soup: BeautifulSoup) -> None:
    """
    Unlink every element and string of the tree, so that it is freed as it is unlinked, a
    node at a time, on the thread that read the page. A tree is a web of references (each
    node to its parent, children, siblings, the nodes before and after it, the page to its
    builder and back): one dropped as it is would wait for the garbage collector's next
    collection of the oldest objects, which frees it in one call that holds the GIL,
    wherever it happens to run (0.1 s for a tree at the page limits, 0.2 s for the two that
    two readers leave). Taking one apart takes 0.04 s, a node at a time. soup.decompose()
    frees no more, and decomposing each child is quadratic in the children of the page.
    The tree is of no use afterwards.
    """
    nodes: list = [soup]
    while nodes:
        attributes = nodes.pop().__dict__  # a Tag's, or a string's
        nodes.extend(attributes.get("contents", ()))
        attributes.clear()


# ── CSS selectors in time linear in the page ─────────────────────────────────

# soupsieve before 4.0 matches a descendant combinator by walking up from every candidate
# through its ancestors, and from every ancestor that matches, up again for the next one:
# time quadratic in the depth of the page for ".a-price .a-offscreen", cubic for
# "x span span" (500 nested <span>, 3 KB, took 95 s with 2.8.3). requirements.txt pins no
# version of it. Selectors of the form below are therefore matched here, in one pass, with
# soupsieve only matching compound selectors (linear in any version).
# A configured selector outside this form (pseudo-classes, sibling combinators...) is not
# used, whatever soupsieve is installed: soupsieve 4 matches any selector in time linear
# in the page, but also proportional to the selector, and a 350-character chain such as
# "b a a ... a:not(b)" took 11 s of CPU on 8,000 nested elements (soupsieve 4.1.4), about
# 70 s at MAX_PAGE_ELEMENTS, on a reader thread that cannot be stopped. Within the form,
# what a selector costs on each element is bounded too (see _select_configured).
_CSS_WHITESPACE = " \t\n\r\f"
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")
_COMPOUND_CHARACTERS = frozenset("-_#.*")  # with ASCII letters and digits, and anything not ASCII


class _SelectorUnusableError(Exception):
    """A selector outside the form or the bounds that _select matches in linear time."""


def _attribute_selector_end(selector: str, start: int) -> int | None:
    """The index after the "]" that closes the "[" at `start` (quotes and escapes honoured), None if none does."""
    quote, index = None, start + 1
    while index < len(selector):
        character = selector[index]
        if character == "\\":
            index += 2
            continue
        if quote:
            if character == quote:
                quote = None
        elif character in "'\"":
            quote = character
        elif character == "]":
            return index + 1
        index += 1
    return None


def _escape_end(text: str, index: int) -> int | None:
    """
    The index after the escape that starts at text[index] ("\\"), as CSS reads one: 1 to 6
    hex digits and one white space after them if there is one ("\\r\\n" is one), or one other
    character; None if there is none ("\\" at the end, or before a newline).
    """
    end = index + 1
    if end == len(text) or text[end] in "\n\r\f":
        return None
    if text[end] in _HEX_DIGITS:
        while end < len(text) and end - index <= 6 and text[end] in _HEX_DIGITS:
            end += 1
        if text.startswith("\r\n", end):
            end += 2
        elif end < len(text) and text[end] in _CSS_WHITESPACE:
            end += 1
    else:
        end += 1
    return end


def _linear_form(selector: str) -> list[list[tuple[str | None, str]]] | None:
    """
    `selector` as its alternatives (","), each a list of (the combinator before it, compound
    selector), if it is made of compound selectors (a type or "*", #ids, .classes,
    [attributes]) joined by descendant (" ") or child (">") combinators; None for anything
    else (pseudo-classes, sibling combinators, namespaces...).
    """
    tokens: list[str] = []  # compound selectors, and " ", ">", ","
    compound: list[str] = []
    index = 0
    while index < len(selector):
        character = selector[index]
        if character == "\\":  # an escaped character belongs to the compound, whatever it is
            end = _escape_end(selector, index)
            if end is None:
                return None
            compound.append(selector[index:end])
            index = end
        elif character == "[":
            end = _attribute_selector_end(selector, index)
            if end is None:
                return None
            compound.append(selector[index:end])
            index = end
        elif character in _CSS_WHITESPACE or character in ">,":
            if compound:
                tokens.append("".join(compound))
                compound = []
            tokens.append(" " if character in _CSS_WHITESPACE else character)
            index += 1
        elif not character.isascii() or character.isalnum() or character in _COMPOUND_CHARACTERS:
            compound.append(character)
            index += 1
        else:
            return None
    if compound:
        tokens.append("".join(compound))

    alternatives: list[list[tuple[str | None, str]]] = []
    current: list[tuple[str | None, str]] = []
    pending: str | None = None  # the combinator before the next compound
    for token in tokens:
        if token == " ":
            if current and pending is None:
                pending = " "
        elif token in (">", ","):
            if not current or pending == ">":
                return None
            if token == ">":
                pending = ">"
            else:
                alternatives.append(current)
                current, pending = [], None
        else:
            current.append((pending if current else None, token))
            pending = None
    if not current or pending == ">":
        return None
    alternatives.append(current)
    return alternatives


# soupsieve reads a selector with regular expressions, one call that holds the GIL for each
# token, and before 4.0 those backtrack: some take time exponential in what they read when
# it is not quite what they expect. A type selector or attribute name with escapes, or
# escapes after "*" ("\31" * 12: 0.3 s of CPU with soupsieve 2.8.3, three times as long for
# each escape more, so "\31" * 20 + "\35" would take more than an hour), a string in quotes
# followed by anything they cannot read ('[a="' + "x" * 20 + '" q]': 0.5 s, twice as long
# for each character more, so 40, within MAX_ATTRIBUTE_SELECTOR_CHARACTERS, would take
# days) or holding a newline. soupsieve 4 reads all of them in linear time. A configured
# selector is used only if each of its compounds is written plainly (see _plainly_written):
# every regular expression soupsieve tries on such a compound either fails at its first
# character or reads the token it is for without going back, but for one thing: soupsieve
# before 4.0 tries a namespace prefix ("svg|") before a type selector and before the name in
# an attribute selector, and goes back over the name when no "|" follows, in time quadratic
# in its length (9 to 14 ms for 512 characters, with 2.8.3). Both are bounded for that: a
# type selector to MAX_TYPE_SELECTOR_CHARACTERS (0.2 to 0.3 ms), an attribute's name to what
# fits in MAX_ATTRIBUTE_SELECTOR_CHARACTERS (0.13 to 0.23 ms).
# Every soupsieve reads the names and escapes of a compound written plainly alike, but they
# do not all pick the same elements with it. soupsieve 4 leaves the contents of a <template>
# out, as browsers do (they are not part of the page), and compares attribute values as
# Selectors Level 4 says. soupsieve before 4.0 matches what a <template> holds as any other
# element (see _SOUPSIEVE_SKIPS_TEMPLATE_CONTENTS: the passes here follow the installed
# soupsieve), takes [x^=""] for any value of x (4: for none), a value with a newline after
# it for that value ([x="a"] picks x="a\n"), ignores case beyond ASCII where it ignores case
# ("i", and the type attribute: [x="é" i] picks x="É"), and minds it on the other
# attributes HTML compares whatever their case ("lang", "method"...).
_ATTRIBUTE_OPERATORS = frozenset({"=", "^=", "$=", "*=", "|=", "!=", "~="})
_ATTRIBUTE_FLAGS = frozenset("iIsS")
_NOT_IN_A_PLAIN_STRING = re.compile(r"[\x00-\x1f\x7f-\x9f\\]")  # control characters and escapes


def _name_start(character: str) -> bool:
    """
    Whether every soupsieve reads `character` as one a CSS name may start with: an ASCII
    letter, "_" or a character from U+00A0 (soupsieve before 4.0 takes none from U+0080 to
    U+009F, soupsieve 4 every one from U+0080).
    """
    return character == "_" or "a" <= character <= "z" or "A" <= character <= "Z" or character >= "\xa0"


def _plain_escape_end(text: str, index: int) -> int | None:
    """
    The index after the escape that starts at text[index] (see _escape_end), if every
    soupsieve reads it as the same character; None if not. soupsieve 4 reads a hex escape
    of a surrogate (U+D800 to U+DFFF) or of a number beyond U+10FFFF as U+FFFD, as CSS does;
    soupsieve before 4.0 reads the first as that surrogate, which no page holds, and cannot
    read the second (ValueError). Either would pick other elements, or none, with the other.
    """
    end = _escape_end(text, index)
    if end is not None and text[index + 1] in _HEX_DIGITS:
        value = int(text[index + 1 : end].rstrip(_CSS_WHITESPACE), 16)
        if 0xD800 <= value <= 0xDFFF or value > 0x10FFFF:
            return None
    return end


def _name_end(text: str, index: int, escapes: bool) -> int | None:
    """
    The index after the CSS name (identifier) that starts at text[index], read with escapes
    if `escapes` (those every soupsieve reads alike: see _plain_escape_end), else none; None
    if no name starts there, or if, read with escapes, it holds a backslash that starts none
    of those (an escape soupsieve versions read apart, or a backslash before a newline or at
    the end). A name is "--", or a "-" if any and then a character a name may start with (see
    _name_start) or an escape; then any more of those, "-" and digits.
    """
    if text.startswith("--", index):
        index += 2
    else:
        if text.startswith("-", index):
            index += 1
        if index < len(text) and _name_start(text[index]):
            index += 1
        elif escapes and text.startswith("\\", index):
            index = _plain_escape_end(text, index)
            if index is None:
                return None
        else:
            return None
    while index < len(text):
        character = text[index]
        if _name_start(character) or character == "-" or "0" <= character <= "9":
            index += 1
        elif escapes and character == "\\":
            index = _plain_escape_end(text, index)
            if index is None:
                return None
        else:
            break
    return index


def _after_spaces(text: str, index: int) -> int:
    while text.startswith(" ", index):
        index += 1
    return index


def _plain_attribute_selector_end(text: str, index: int) -> int | None:
    """
    The index after the attribute selector that starts at text[index] ("["), if it is
    written plainly: a name, then an operator (_ATTRIBUTE_OPERATORS) and a value if any (a
    name, or a string in quotes with no control character or backslash), then an "i" or "s"
    flag if any, with spaces around them if any; None if not: no escape, namespace, comment,
    or white space but spaces.
    """
    index = _name_end(text, _after_spaces(text, index + 1), escapes=False)
    if index is None:
        return None
    index = _after_spaces(text, index)
    if text.startswith("]", index):
        return index + 1
    if text.startswith("=", index):
        index += 1
    elif text[index : index + 2] in _ATTRIBUTE_OPERATORS:
        index += 2
    else:
        return None
    index = _after_spaces(text, index)
    quote = text[index : index + 1]
    if quote in ('"', "'"):
        end = text.find(quote, index + 1)
        if end == -1 or _NOT_IN_A_PLAIN_STRING.search(text, index + 1, end):
            return None
        index = end + 1
    else:
        index = _name_end(text, index, escapes=False)
        if index is None:
            return None
    index = _after_spaces(text, index)
    if text[index : index + 1] in _ATTRIBUTE_FLAGS:
        index = _after_spaces(text, index + 1)
    return index + 1 if text.startswith("]", index) else None


def _plainly_written(compound: str) -> bool:
    """
    Whether a compound selector (of _linear_form) is written plainly, as soupsieve 4 reads in
    time linear in it (soupsieve before 4.0 too, but for its names that may hold a namespace
    prefix, which are bounded) and every soupsieve reads with the same names (each compares
    attribute values its own way): see _ATTRIBUTE_OPERATORS. That is a type selector (a name
    with no escape, of MAX_TYPE_SELECTOR_CHARACTERS at most) or "*" if any, then #ids and
    .classes (names, with escapes if any: see _plain_escape_end) and attribute selectors
    written plainly (see _plain_attribute_selector_end), and nothing else.
    """
    index = 1 if compound.startswith("*") else _name_end(compound, 0, escapes=False) or 0
    if index > MAX_TYPE_SELECTOR_CHARACTERS:
        return False
    while index < len(compound):
        if compound[index] in "#.":
            index = _name_end(compound, index + 1, escapes=True)
        elif compound[index] == "[":
            index = _plain_attribute_selector_end(compound, index)
        else:
            return False
        if index is None:
            return False
    return True


def _first_match(
    soup: BeautifulSoup,
    alternatives: list[list[tuple[str | None, str]]],
    known: dict[str, list[Tag]] | None = None,
) -> Tag | None:
    """
    The first element, in document order, that one of the alternatives matches, as
    soup.select_one() finds it, in time linear in the page: a pass of soupsieve over the
    page for each compound selector (not for those in `known`, with the elements each
    matches in document order), then one pass in document order in which an element
    takes from its parent which compounds its ancestors matched (a bit per compound).
    The page itself is no element: "* > span" does not match a <span> at the top.
    """
    elements_of: dict[str, list[Tag]] = dict(known or {})  # compound: the elements it matches

    def matches_something(alternative: list[tuple[str | None, str]]) -> bool:
        for _combinator, compound in reversed(alternative):  # the last compound is the most telling
            if compound not in elements_of:
                elements_of[compound] = soup.select(compound)
            if not elements_of[compound]:
                return False
        return True

    alternatives = [alternative for alternative in alternatives if matches_something(alternative)]
    first = after_ancestor = after_parent = last = 0
    compounds: dict[str, int] = {}
    position = 0
    for alternative in alternatives:
        for index, (combinator, compound) in enumerate(alternative):
            bit = 1 << position
            compounds[compound] = compounds.get(compound, 0) | bit
            if combinator is None:
                first |= bit
            elif combinator == " ":
                after_ancestor |= bit
            else:
                after_parent |= bit
            if index == len(alternative) - 1:
                last |= bit
            position += 1
    if not last:  # no alternative left: one of its compounds matches nothing
        return None
    matched: dict[int, int] = {}  # id(element): the compounds it matches
    for compound, bits in compounds.items():
        for element in elements_of[compound]:
            matched[id(element)] = matched.get(id(element), 0) | bits
    here: dict[int, int] = {}  # id(element): the compounds it matches with what is above it
    above: dict[int, int] = {}  # id(element): the compounds its ancestors match that way
    for element in soup.find_all(True):
        parent = id(element.parent)
        at_parent = here.get(parent, 0)
        ancestors = above.get(parent, 0) | at_parent
        bits = matched.get(id(element), 0)
        if bits:
            bits &= first | (after_ancestor & (ancestors << 1)) | (after_parent & (at_parent << 1))
            if bits & last:
                return element
            if bits:
                here[id(element)] = bits
        if ancestors:
            above[id(element)] = ancestors
    return None


def _attribute_selectors(form: list[list[tuple[str | None, str]]]) -> list[str]:
    """The attribute selectors ("[...]") of the compounds in `form`, as written."""
    found = []
    for alternative in form:
        for _combinator, compound in alternative:
            index = 0
            while index < len(compound):
                if compound[index] == "\\":  # an escaped character, "\[" included
                    index += 2
                elif compound[index] == "[":
                    end = _attribute_selector_end(compound, index) or len(compound)
                    found.append(compound[index:end])
                    index = end
                else:
                    index += 1
    return found


def _attribute_selector_characters(form: list[list[tuple[str | None, str]]]) -> int:
    """How many characters the attribute selectors of the compounds in `form` hold together."""
    return sum(len(written) for written in _attribute_selectors(form))


def _soupsieve_before_4() -> bool:
    try:
        return int(soupsieve.__version__.split(".")[0]) < 4
    except (AttributeError, ValueError):
        return True  # not a version this can read: taken for the slower one


_SOUPSIEVE_BEFORE_4 = _soupsieve_before_4()


def _matched_slowly(attribute_selector: str) -> bool:
    """
    Whether soupsieve matches this attribute selector ("[...]", as written) by trying every
    position of the attribute's value (see MAX_ATTRIBUTE_SELECTOR_CHARACTERS): "~=", and
    "*=" or "$=" with soupsieve before 4.0. An operator is two characters side by side in
    any selector soupsieve reads (an escaped one is part of a name), so it is looked for
    anywhere in the selector: one whose value holds "~=" is not used either.
    """
    if "~=" in attribute_selector:
        return True
    return _SOUPSIEVE_BEFORE_4 and ("*=" in attribute_selector or "$=" in attribute_selector)


def _bounded_form(selector: str) -> list[list[tuple[str | None, str]]]:
    """
    `selector` as _linear_form reads it, if it is of that form, each compound written
    plainly (see _plainly_written) and within the bounds above (MAX_SELECTOR_COMPOUNDS,
    MAX_ATTRIBUTE_SELECTOR_CHARACTERS, no attribute selector _matched_slowly);
    _SelectorUnusableError if not. Nothing of soupsieve's is called to tell.
    """
    form = _linear_form(selector)
    if form is None:
        raise _SelectorUnusableError("not a selector matched in linear time")
    if not all(_plainly_written(compound) for alternative in form for _combinator, compound in alternative):
        raise _SelectorUnusableError("not written plainly")
    if sum(len(alternative) for alternative in form) > MAX_SELECTOR_COMPOUNDS:
        raise _SelectorUnusableError("too many compound selectors")
    if _attribute_selector_characters(form) > MAX_ATTRIBUTE_SELECTOR_CHARACTERS:
        raise _SelectorUnusableError("too much attribute selector text")
    if any(_matched_slowly(written) for written in _attribute_selectors(form)):
        raise _SelectorUnusableError("an attribute operator soupsieve matches slowly")
    return form


def _soupsieve_selectors(form: list[list[tuple[str | None, str]]]) -> list[str]:
    """
    What _select hands soupsieve for a selector of _linear_form: the alternatives as one
    selector list if none has a combinator (soupsieve matches that in linear time), else
    each compound selector alone (see _first_match). The list is written anew, ", " between
    the alternatives: soupsieve before 4.0 takes the first of several blanks before a comma
    or a child combinator for a descendant combinator, and refuses the selector ("a  , b").
    """
    if all(len(alternative) == 1 for alternative in form):
        return [", ".join(alternative[0][1] for alternative in form)]
    return [compound for alternative in form for _combinator, compound in alternative]


def _select(soup: BeautifulSoup, selector: str) -> Tag | None:
    """
    soup.select_one(selector) in time linear in the page, whichever soupsieve is installed;
    _SelectorUnusableError for a selector outside _linear_form or beyond the bounds above
    (see _bounded_form). The page itself is taken for no element (see _first_match), as
    soupsieve 4 takes it: soupsieve before 4.0 takes it for one that "*" matches, so its own
    select_one answers "* > span" with a <span> at the top of the page, where this answers
    with one in an element.
    """
    form = _bounded_form(selector)
    if all(len(alternative) == 1 for alternative in form):  # no combinator: soupsieve is linear
        return soup.select_one(_soupsieve_selectors(form)[0])
    return _first_match(soup, form)


def _simple_selectors(compound: str) -> str:
    """
    The #id, .class and [attribute] selectors of a compound selector, as the character each
    starts with ("#.[" for "a#x.b[c]"): soupsieve reads an attribute of every element it
    tries the compound on for those. The type selector and "*" read none.
    """
    kinds, index = [], 0
    while index < len(compound):
        character = compound[index]
        if character == "\\":  # an escaped character, "\#", "\." and "\[" included
            index += 2
        elif character == "[":
            kinds.append("[")
            index = _attribute_selector_end(compound, index) or len(compound)
        else:
            if character in "#.":
                kinds.append(character)
            index += 1
    return "".join(kinds)


def _case_insensitive_attribute_selectors(selector: str) -> int:
    """
    How many attribute selectors of `selector` soupsieve compares by lowering the attribute's
    whole value (see MAX_CASE_INSENSITIVE_ATTRIBUTE_SELECTORS), on its own reading of the
    selector: none with soupsieve before 4.0, which compiles them into patterns that ignore
    the case instead.
    """
    if _SOUPSIEVE_BEFORE_4:
        return 0
    found, compounds = 0, list(soupsieve.compile(selector).selectors)
    while compounds:  # every compound: of each alternative, and before each combinator
        compound = compounds.pop()
        for attribute in getattr(compound, "attributes", ()):
            # A soupsieve that does not say whether it ignores the case is taken to lower every value.
            if attribute.pattern is not None and getattr(attribute, "ignore_case", True):
                found += 1
        compounds.extend(getattr(compound, "relation", ()))
        for nested in getattr(compound, "selectors", ()):
            compounds.extend(nested)
    return found


def _check_configured(selector: object) -> None:
    """
    ScrapeError (SELECTOR_UNUSABLE) unless `selector`, from the competitor's configuration,
    can be applied: of the form, written plainly and within the bounds _select matches in
    linear time (see _bounded_form), what _select hands soupsieve CSS that soupsieve reads
    (see _soupsieve_selectors), no longer than MAX_SELECTOR_LENGTH, with no more #id, .class and
    [attribute] selectors than MAX_SELECTOR_SIMPLE_SELECTORS in all, no more #ids than
    MAX_IDS_PER_COMPOUND in a compound, and no more attribute selectors that soupsieve
    compares whatever the case than MAX_CASE_INSENSITIVE_ATTRIBUTE_SELECTORS (the work on
    each element is bounded). No page is needed to tell: a selector that cannot be applied
    is refused before the page is fetched (see scrape_price), and again wherever it would be
    applied.
    """
    if not isinstance(selector, str) or len(selector) > MAX_SELECTOR_LENGTH:
        raise ScrapeError(SELECTOR_UNUSABLE)
    try:
        form = _bounded_form(selector)
        tests = [_simple_selectors(compound) for alternative in form for _combinator, compound in alternative]
        if sum(len(kinds) for kinds in tests) > MAX_SELECTOR_SIMPLE_SELECTORS or any(
            kinds.count("#") > MAX_IDS_PER_COMPOUND for kinds in tests
        ):
            raise _SelectorUnusableError("too many #id, .class or [attribute] selectors")
        written = _soupsieve_selectors(form)
        for css in written:  # what soupsieve would refuse even so (nothing written plainly is known to be)
            soupsieve.compile(css)
        if sum(map(_case_insensitive_attribute_selectors, written)) > MAX_CASE_INSENSITIVE_ATTRIBUTE_SELECTORS:
            raise _SelectorUnusableError("more attribute values lowered than the bound")
    except Exception:  # not of the form, beyond a bound, or not CSS soupsieve reads
        raise ScrapeError(SELECTOR_UNUSABLE) from None


def _select_configured(soup: BeautifulSoup, selector: object) -> Tag | None:
    """
    The first element a selector from the competitor's configuration picks, or ScrapeError
    if it cannot be applied (see _check_configured).
    """
    _check_configured(selector)
    try:
        return _select(soup, selector)
    except Exception:  # nothing is expected (what _select hands soupsieve was compiled above): not applied
        raise ScrapeError(SELECTOR_UNUSABLE) from None


def _compile_soupsieve_patterns() -> None:
    """
    soupsieve 4 compiles each of its own patterns the first time it reads a selector that
    needs it (about 0.2 s of CPU for them all): they are compiled here, at import, and
    not on the event loop when the first configured selector is checked (see
    _check_configured). Reading an attribute selector tries every pattern before its own,
    and the combinators' is the last. soupsieve before 4.0 compiles them when imported.
    """
    soupsieve.compile('[a="b" i] > c#d.e, f g')


_compile_soupsieve_patterns()


def _soupsieve_skips_template_contents() -> bool:
    """
    Whether the installed soupsieve leaves the contents of a <template> out of what it
    matches, as browsers do (they are not part of the page; the <template> itself is
    matched): soupsieve 4 does, 2.8.3 matches them as any other
    element. Asked of soupsieve, on a page of one <template>, whichever is installed.
    """
    soup = parse_page("<template><b></b></template>")
    try:
        return soup.select_one("b") is None
    finally:
        take_apart(soup)


_SOUPSIEVE_SKIPS_TEMPLATE_CONTENTS = _soupsieve_skips_template_contents()


# Tried in order when nothing better names the price. Two have descendant combinators.
COMMON_PRICE_SELECTORS = (
    "[data-price]",
    ".price",
    ".product-price",
    ".current-price",
    "#price",
    '[itemprop="price"]',
    ".a-price .a-offscreen",  # Amazon
    ".price-current",  # Newegg
    ".priceView-hero-price span",  # Best Buy
)
_COMMON_FORMS = {selector: _linear_form(selector) for selector in COMMON_PRICE_SELECTORS}

# What the compounds of the common selectors match, all but one found in one pass over the
# page instead of a pass of soupsieve each (eleven when nothing is found). On a page that
# html.parser and Beautiful Soup built, soupsieve's ".x" matches the elements whose class
# list holds the word "x", "#x" those whose id is "x", "[x]" those with an attribute named
# x, and "span" the <span> elements: html.parser lowers tag and attribute names, soupsieve
# compares them lowered and classes and ids as they are. Selecting from the page, as here,
# soupsieve 4 matches none of the elements a <template> holds (see
# _SOUPSIEVE_SKIPS_TEMPLATE_CONTENTS), and the pass then leaves them out too.
# '[itemprop="price"]' compares a value and is left to soupsieve, on a page with an itemprop
# attribute where soupsieve looks (none can match on another).
_COMMON_CLASSES = frozenset(
    {"price", "product-price", "current-price", "a-price", "a-offscreen", "price-current", "priceView-hero-price"}
)
_COMMON_COMPOUNDS_FOUND_IN_ONE_PASS = frozenset({"[data-price]", "#price", "span"} | {"." + c for c in _COMMON_CLASSES})
_ITEMPROP_PRICE = '[itemprop="price"]'
_CSS_WORDS = re.compile("[^ \t\r\n\f]+")  # soupsieve's words of a class attribute that is a string


class _CommonMatches:
    """
    The elements the compounds of COMMON_PRICE_SELECTORS match on a page, in document order,
    from one pass, as the installed soupsieve matches them (see _COMMON_CLASSES).
    """

    def __init__(self, soup: BeautifulSoup) -> None:
        self._soup = soup
        self._has_itemprop = False
        found: dict[str, list[Tag]] = {compound: [] for compound in _COMMON_COMPOUNDS_FOUND_IN_ONE_PASS}
        skip = 0  # elements still to leave out: those of a <template>, when soupsieve leaves them out
        for element in soup.find_all(True):
            if skip:
                skip -= 1
                continue
            name = element.name
            if name == "template" and _SOUPSIEVE_SKIPS_TEMPLATE_CONTENTS and element.contents:
                # Its elements come next, in document order: counted here, then passed over.
                skip = sum(1 for descendant in element.descendants if isinstance(descendant, Tag))
            attributes = element.attrs
            if name == "span":
                found["span"].append(element)
            if "data-price" in attributes:
                found["[data-price]"].append(element)
            if attributes.get("id") == "price":
                found["#price"].append(element)
            if "itemprop" in attributes:
                self._has_itemprop = True
            classes = attributes.get("class")
            if classes:
                if isinstance(classes, str):  # not split into a list (another tree builder)
                    classes = _CSS_WORDS.findall(classes)
                for word in _COMMON_CLASSES.intersection(classes):
                    found["." + word].append(element)
        self._found = found

    def first(self, selector: str) -> Tag | None:
        """What soup.select_one(selector) finds, for a selector of COMMON_PRICE_SELECTORS."""
        form = _COMMON_FORMS[selector]
        if len(form) == 1 and len(form[0]) == 1:  # one compound
            compound = form[0][0][1]
            if compound in self._found:
                return next(iter(self._found[compound]), None)
            if compound == _ITEMPROP_PRICE and not self._has_itemprop:
                return None
            return self._soup.select_one(selector)
        return _first_match(self._soup, form, self._found)  # soupsieve for any compound not found here


# ── Prices ───────────────────────────────────────────────────────────────────


def _of_a_number(character: str) -> bool:
    return character.isdecimal() or character in ".,"


def _price_text(text: str) -> str:
    """
    The part of `text` a price is looked for in: its first MAX_PRICE_TEXT_CHARACTERS,
    blanks around it apart, and not the start of a number that goes on after them (its
    first digits alone would be another price).
    """
    text = text.strip()
    if len(text) <= MAX_PRICE_TEXT_CHARACTERS:
        return text
    end = MAX_PRICE_TEXT_CHARACTERS
    if _of_a_number(text[end]):
        while end and _of_a_number(text[end - 1]):
            end -= 1
    return text[:end]


# What a page writes the earlier price in when it asks another one now.
_CROSSED_OUT = ("del", "s", "strike")


def _price_texts(element: Tag) -> Iterator[str]:
    """
    The texts to look for the price of `element` in, the best first. On sale: the <ins> of
    WooCommerce's "<del>$20.00</del> <ins>$18.00</ins>", then what is not crossed out.
    """
    if element.find(["ins", *_CROSSED_OUT]):
        now = element.find("ins")
        if now:
            yield now.get_text(strip=True)
        left, waiting = [], [element]
        while waiting:
            node = waiting.pop()
            if type(node) is NavigableString:  # not a comment, a script or a style sheet
                left.append(node.strip())
            elif isinstance(node, Tag) and (node is element or node.name not in _CROSSED_OUT):
                waiting.extend(reversed(node.contents))
        yield "".join(left)
    yield element.get_text(strip=True)


# ── Amazon ───────────────────────────────────────────────────────────────────

# The marketplaces, and what each sells in. To a visitor from another country Amazon shows that one's currency, by its
# code ("EUR94.91" on amazon.com).
_AMAZON_CURRENCIES = {
    **{"com": "USD", "ca": "CAD", "com.mx": "MXN", "com.br": "BRL", "com.au": "AUD", "sg": "SGD", "co.jp": "JPY"},
    **{"co.uk": "GBP", "de": "EUR", "fr": "EUR", "it": "EUR", "es": "EUR", "nl": "EUR", "com.be": "EUR", "ie": "EUR"},
    **{"se": "SEK", "pl": "PLN", "com.tr": "TRY", "in": "INR", "ae": "AED", "sa": "SAR", "eg": "EGP", "co.za": "ZAR"},
}
# A product page of Amazon's shows the prices of many products ("1 offer from ...", "Customers also viewed"), and the
# product's own in these elements, by their ids, the best first. They hold none when Amazon does not sell the product,
# or not to the country that asks. The first price of the page was taken then, from a hidden text that can lack the
# decimal point: a camera got the "EUR1,39034" of another one, read as 1.39 (BUG-1117).
_AMAZON_OWN_PRICE = (
    "corePriceDisplay_desktop_feature_div",
    "corePrice_desktop",
    "corePrice_feature_div",
    "apex_desktop",
)
_AMAZON_PRICE_TO_PAY = frozenset({"apex-pricetopay-value", "priceToPay", "apexPriceToPay"})  # classes
_AMAZON_NOT_ON_SALE = "outOfStock"  # the id of what stands in their place
_AMAZON_ROBOT_CHECK = re.compile("/errors/validateCaptcha")  # where the form of that page goes


def _amazon_currency(address: str) -> str | None:
    """What the Amazon marketplace at this address sells in; None for an address that is not one's."""
    try:
        host = urlsplit(address).hostname or ""
    except ValueError:
        return None
    before, amazon, country = host.rpartition("amazon.")
    return _AMAZON_CURRENCIES.get(country) if amazon and (not before or before.endswith(".")) else None


def _amazon_price_text(price: Tag) -> str:
    """
    An .a-price of Amazon's as "EUR 1390.34": the whole part and the cents that it shows. Its hidden text (.a-offscreen)
    can be empty or lack the decimal point, and is taken only when there is no whole part.
    """
    symbol, whole, cents = (
        found.get_text(strip=True) if (found := price.find(class_=f"a-price-{part}")) else ""
        for part in ("symbol", "whole", "fraction")
    )
    whole, cents = re.sub(r"\D+", "", whole), re.sub(r"\D+", "", cents)
    if whole:
        return f"{symbol} {whole}.{cents}" if cents else f"{symbol} {whole}"
    hidden = price.find(class_="a-offscreen")
    return hidden.get_text(strip=True) if hidden else ""


def _amazon_price_texts(soup: BeautifulSoup) -> Iterator[str]:
    """What the product of an Amazon page costs, as each element that holds its own price says it."""
    own: dict[str, Tag] = {}
    for element in soup.find_all(id=list(_AMAZON_OWN_PRICE)):
        own.setdefault(element["id"], element)
    for name in _AMAZON_OWN_PRICE:
        prices = own[name].find_all(class_="a-price", limit=20) if name in own else []
        prices = [price for price in prices if price.get("data-a-strike") != "true"]  # a list price, crossed out
        to_pay = [price for price in prices if _AMAZON_PRICE_TO_PAY.intersection(price["class"])]
        yield from map(_amazon_price_text, (to_pay or prices)[:1])  # of a range the lower end


# ── JSON-LD ──────────────────────────────────────────────────────────────────


def _types(node: dict) -> set[str]:
    """The schema.org types of a node: "Product", "https://schema.org/Product", or a list of them."""
    types = node.get("@type")
    names = types if isinstance(types, list) else [types]
    return {name.rpartition("/")[2] for name in names if isinstance(name, str)}


def _nodes(data: object) -> Iterator[dict]:
    """The nodes at the top of a JSON-LD document, its lists and "@graph"s (WooCommerce) opened."""
    waiting = collections.deque([data])
    while waiting:
        node = waiting.popleft()
        if isinstance(node, list):
            waiting.extend(node)
        elif isinstance(node, dict):
            yield node
            waiting.append(node.get("@graph"))


def _as_list(value: object) -> list:
    return value if isinstance(value, list) else [value]


def _offers(product: dict) -> Iterator[dict]:
    """The offers of a Product, or of the variants of a ProductGroup (Shopify)."""
    for node in (product, *_as_list(product.get("hasVariant"))):
        if isinstance(node, dict):
            yield from (offer for offer in _as_list(node.get("offers")) if isinstance(offer, dict))


def _currency_of_offer(offer: dict) -> str | None:
    """The currency an offer names, itself or in a price specification (WooCommerce)."""
    nodes = (node for node in (offer, *_as_list(offer.get("priceSpecification"))) if isinstance(node, dict))
    return next(filter(None, (currency_code(node.get("priceCurrency")) for node in nodes)), None)


# Whether a product can be ordered now: schema.org's ItemAvailability and the words of the meta tags, letters only
_CAN_BE_ORDERED = {
    "instock": True,
    "instoreonly": True,
    "limitedavailability": True,
    "onlineonly": True,
    "preorder": True,
    "presale": True,
    "backorder": True,
    "madetoorder": True,
    "availablefororder": True,
    "outofstock": False,
    "oos": False,
    "soldout": False,
    "discontinued": False,
    "reserved": False,
}


def _can_be_ordered(availability: object) -> bool | None:
    """What "https://schema.org/InStock", "InStock" or "in stock" says; None for a value that says neither."""
    if not isinstance(availability, str):
        return None
    return _CAN_BE_ORDERED.get(re.sub(r"[^a-z]", "", availability.rpartition("/")[2].lower()))


class _Offered(NamedTuple):
    """An offer in a page's JSON-LD that has a price."""

    price: Decimal
    raw_text: str
    currency: str | None
    can_be_ordered: bool | None  # None when it does not say
    address: str | None  # its own: Shopify names the variant in it, "https://shop.example/products/mug?variant=123"


def _choice_in(address: str | None) -> dict[str, str]:
    """What an address chooses on its page: the parameters of its query."""
    try:
        return dict(parse_qsl(urlsplit(address).query)) if isinstance(address, str) else {}
    except ValueError:  # no address: "http://[mug"
        return {}


def _meta(soup: BeautifulSoup, name: str) -> str | None:
    meta = soup.find("meta", property=name) or soup.find("meta", attrs={"name": name})
    return meta.get("content") if meta else None


def _offered_at(offer: dict) -> Iterator[object]:
    """
    Where an offer says its price, the best first: `price`, an AggregateOffer's `lowPrice`, or a
    price specification that is not of another price (a list price, one crossed out).
    """
    yield offer.get("price")
    yield offer.get("lowPrice")
    for specification in _as_list(offer.get("priceSpecification")):
        if isinstance(specification, dict) and str(specification.get("priceType") or "SalePrice").endswith("SalePrice"):
            yield specification.get("price")


class PageReading(NamedTuple):
    """What a page says about its product."""

    price: Decimal | None
    raw_text: str | None  # what the price was read from
    is_available: bool
    currency: str | None


@dataclass
class ScrapeResult:
    """Result of a price scrape attempt."""

    success: bool
    price: Decimal | None = None
    currency: str | None = None  # ISO 4217; None when the page does not say whose "$" it is
    is_available: bool = True
    error: str | None = None
    raw_price_text: str | None = None
    scraped_at: datetime = None

    def __post_init__(self):
        if self.scraped_at is None:
            self.scraped_at = datetime.now(UTC)


def _config(competitor: Competitor) -> dict:
    config = competitor.scraping_config
    return config if isinstance(config, dict) else {}


def _configured_headers(config: dict) -> dict[str, str]:
    """The headers of scraping_config["headers"] that may be sent: CONFIGURABLE_HEADERS with values safe_fetch accepts."""
    configured = config.get("headers")
    if not isinstance(configured, dict):
        return {}
    usable, dropped = {}, 0
    for name, value in configured.items():
        if (
            isinstance(name, str)
            and name.lower() in CONFIGURABLE_HEADERS
            and isinstance(value, str)
            and value.isascii()
            and value.isprintable()
            and len(value) <= safe_fetch.MAX_HEADER_VALUE_LENGTH
        ):
            usable[name.lower()] = value
        else:
            dropped += 1
    if dropped:
        logger.warning(
            "Scraping config: %d request header(s) not sent (only %s may be set)", dropped, sorted(CONFIGURABLE_HEADERS)
        )
    return usable


_SCHEME = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*:")


def page_url(url: object) -> str:
    """
    The stored URL as fetched: surrounding blanks dropped, and https:// before a bare host
    ("shop.example/p/1", which the competitor forms accept). A URL with any scheme keeps
    it (safe_fetch fetches http and https only).
    """
    if not isinstance(url, str):
        return ""
    url = url.strip()
    if url and not _SCHEME.match(url):
        url = "https://" + url
    return url


class CompetitorScraperService:
    """
    Service for scraping competitor product prices.

    Supports multiple extraction methods:
    - CSS selectors (default)
    - XPath (future)
    - JSON-LD structured data
    - Open Graph meta tags
    """

    # Default request headers. User-Agent goes as safe_fetch's user_agent; encoding and
    # connection handling are safe_fetch's (identity encoding). The shop is told who asks: until 2026-12-31 it
    # was "Chrome on Windows" (BUG-679).
    DEFAULT_HEADERS = {
        "User-Agent": safe_fetch.DEFAULT_USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.5",
    }

    # ========== NEW: Price validation thresholds (ratio-based, works for any price) ==========
    # Maximum ratio increase from last known price (5x = 500% increase)
    MAX_PRICE_INCREASE_RATIO = Decimal("5.0")
    # Minimum ratio from last known price (0.1x = 90% decrease)
    MIN_PRICE_DECREASE_RATIO = Decimal("0.1")
    # Maximum ratio between a page's first price and our product's price: 20 times ours is suspicious, and so is
    # a 20th of it
    MAX_COMPETITOR_VS_OUR_PRICE_RATIO = Decimal("20.0")
    # Up to this ratio, either way, a price is near ours (as in the audits: PLAUSIBLE_PRICE_FACTOR)
    NEAR_OUR_PRICE_RATIO = Decimal("3.0")
    # ========== END NEW ==========

    def __init__(self, timeout: float = 30.0, max_retries: int = 3):
        self.timeout = timeout  # seconds for the whole fetch, every attempt included
        self.max_retries = max_retries

    async def scrape_price(
        self,
        competitor_product: CompetitorProduct,
        competitor: Competitor,
        our_product_price: Decimal | None = None,  # NEW: Added parameter
        last_entry: CompetitorPriceHistory | None = None,
        our_currency: str | None = None,
    ) -> ScrapeResult:
        """
        Scrape the current price for a competitor product.

        Args:
            competitor_product: The competitor product mapping
            competitor: The competitor entity (contains scraping config)
            our_product_price: Our product's current price, the measure for a price that no other is known to
            last_entry: The newest entry of the listing's price history (for validation)
            our_currency: The currency our product is sold in: a shop that sells in several countries is
                asked for the price in one of its countries

        Returns:
            ScrapeResult with price or error. `error` is one of this module's fixed
            messages: no exception text and nothing the remote sent.
        """
        url = competitor_product.competitor_product_url
        config = _config(competitor)

        try:
            # A configured selector that cannot be applied fails every scrape, whatever the page
            # holds: refused before the page is fetched.
            for key in ("price_selector", "out_of_stock_selector"):
                if config.get(key):
                    _check_configured(config[key])

            # Fetch the page (ScrapeError when it cannot be had)
            page = await self._fetch_page(url, config, country_paying_in(currency_code(our_currency)))

            # Decode and parse it and look for the price and the availability, off the event loop
            price, raw_text, is_available, currency = await self._read_page(page, config)
            currency = currency or currency_code(config.get("currency"))

            if price is None:
                return ScrapeResult(success=False, error=NO_PRICE, raw_price_text=raw_text)

            # ========== NEW: Price anomaly detection ==========
            # The last price is no measure for one in another currency (BUG-625). Beside the price that is
            # stored, the one the page showed last will do: either can be a mistake that the other sets
            # right, the stored one typed in, the page's misread (BUG-836).
            last_prices, shown = [], None
            if can_be_compared(currency, competitor_product.currency):
                last_prices.append(competitor_product.current_price)
            if last_entry is not None and self._can_follow(last_entry, competitor_product, currency):
                shown = last_entry.new_price
                last_prices.append(shown)
            last_prices = [known for known in last_prices if known]
            # Our own price is the measure for a first one. A price near ours also gets past a stored one that
            # no page has shown: a search can have found that in a text about the shipping (BUG-1172).
            ours = our_product_price if can_be_compared(currency, our_currency) else None
            if not last_prices or (
                self._is_near(price, ours) and shown is None and competitor_product.last_price_update is None
            ):
                last_prices.append(None)
            validations = [
                self._validate_price(
                    price=price,
                    last_price=last_price,
                    our_product_price=None if last_price else ours,
                    url=url,
                    currency=currency,
                )
                for last_price in last_prices
            ]
            validation_result = next((result for result in validations if result["valid"]), validations[0])

            if not validation_result["valid"]:
                logger.warning(
                    "Price anomaly rejected for %r: scraped=%s, last=%s, reason=%s",
                    str(url)[:200],
                    price,
                    competitor_product.current_price,
                    validation_result["reason"],
                )
                return ScrapeResult(
                    success=False, error=f"Price anomaly: {validation_result['reason']}", raw_price_text=raw_text
                )
            # ========== END NEW ==========

            return ScrapeResult(
                success=True,
                price=price,
                currency=currency,
                is_available=is_available,
                raw_price_text=raw_text,
            )

        except ScrapeError as e:
            return ScrapeResult(success=False, error=str(e))
        except Exception as e:
            # The type only, no traceback (R10-F): a traceback ends with the exception's text,
            # which can quote the page, and its frames hold the configured headers.
            logger.error("Scraping error for %r: %s", str(url)[:200], type(e).__name__)
            return ScrapeResult(success=False, error=UNEXPECTED)

    def _is_near(self, price: Decimal, ours: Decimal | None) -> bool:
        """Whether the price is at most NEAR_OUR_PRICE_RATIO times our own, and not below ours divided by it."""
        if not ours or ours < 0:
            return False
        return ours / self.NEAR_OUR_PRICE_RATIO <= price <= ours * self.NEAR_OUR_PRICE_RATIO

    # ========== NEW: Price validation method ==========
    def _validate_price(
        self,
        price: Decimal,
        last_price: Decimal | None,
        our_product_price: Decimal | None = None,
        url: str = "",
        currency: str | None = None,
    ) -> dict:
        """
        Validate scraped price for anomalies.

        Uses ratio-based checks that work for ANY product regardless of price range.
        A $10 product and a $10,000 product both use the same validation logic.

        Checks:
        1. Price must be positive
        2. If we have a last known price, new price must be within reasonable ratio
        3. If we have our product's price, competitor shouldn't be wildly different
        4. Price must fit the price columns (NUMERIC(10, 2))

        Args:
            price: The scraped price to validate
            last_price: Last known competitor price (may be None for first scrape)
            our_product_price: Our product's current price (may be None)
            url: URL being scraped (for logging only)
            currency: Of the prices, for the reason (a merchant reads it)

        Returns:
            dict with 'valid' (bool) and 'reason' (str if invalid)
        """
        scraped = f"Price {amount_text(price, currency)}"

        # Check 1: Price must be positive
        if price <= Decimal("0"):
            return {"valid": False, "reason": f"{scraped} is zero or negative"}

        # Check 2: Compare to last known price (if available)
        if last_price and last_price > Decimal("0"):
            ratio = price / last_price

            # Reject massive increases (e.g., $39 -> $2095 is 53x)
            if ratio > self.MAX_PRICE_INCREASE_RATIO:
                return {
                    "valid": False,
                    "reason": (
                        f"{scraped} is {ratio:.1f}x the last price {amount_text(last_price, currency)}. "
                        f"Max allowed increase is {self.MAX_PRICE_INCREASE_RATIO}x"
                    ),
                }

            # Reject massive decreases (likely scraping wrong element)
            if ratio < self.MIN_PRICE_DECREASE_RATIO:
                return {
                    "valid": False,
                    "reason": (
                        f"{scraped} is only {ratio:.1%} of last price {amount_text(last_price, currency)}. "
                        f"Min allowed is {self.MIN_PRICE_DECREASE_RATIO:.0%}"
                    ),
                }

        # Check 3: Compare to our product's price (if available)
        if our_product_price and our_product_price > Decimal("0"):
            highest = our_product_price * self.MAX_COMPETITOR_VS_OUR_PRICE_RATIO
            lowest = our_product_price / self.MAX_COMPETITOR_VS_OUR_PRICE_RATIO

            # Competitor being 20x our price, or a 20th of it, is almost certainly a scraping error
            if not lowest <= price <= highest:
                return {
                    "valid": False,
                    "reason": (
                        f"{scraped} is too far from your price of {amount_text(our_product_price, currency)}, so the "
                        "page was probably misread. If it is right, type it in"
                    ),
                }

        # Check 4: the price columns hold at most 99,999,999.99
        if price > LARGEST_PRICE:
            largest = amount_text(LARGEST_PRICE, currency)
            return {"valid": False, "reason": f"{scraped} is above the largest price stored ({largest})"}

        # All checks passed
        return {"valid": True, "reason": None}

    # ========== END NEW ==========

    async def _fetch_page(self, url: str, config: dict, country: str | None = None) -> safe_fetch.FetchResult:
        """
        The page, fetched with core.safe_fetch (every hop checked and pinned, at most
        MAX_REDIRECTS redirects, MAX_PAGE_BYTES, one deadline of self.timeout seconds for
        every attempt together): its final answer, 2xx, as it came (it is decoded with the
        page's parse: see _read_page). Raises ScrapeError with a fixed message.

        Retried, up to max_retries attempts while time remains: a failed connection, a
        timeout and a 5xx answer. Not retried: a URL or an answer safe_fetch refuses
        (the same next time) and any other status.

        A Shopify shop with several markets shows the prices of the visitor's country: the one chosen in
        the shop, which this cookie holds, else the one the request comes from. For us that is where our
        server stands: a shop's dollars came as euros, and could not be compared (BUG-683).
        """
        url = page_url(url)
        headers = {name.lower(): value for name, value in self.DEFAULT_HEADERS.items() if name != "User-Agent"}
        if country:
            headers["cookie"] = f"localization={country}"
        headers.update(_configured_headers(config))
        loop = asyncio.get_running_loop()
        give_up_at = loop.time() + self.timeout
        failure = FETCH_FAILED

        for attempt in range(self.max_retries):
            remaining = give_up_at - loop.time()
            if remaining <= 0:
                break
            try:
                result = await safe_fetch.fetch(
                    url,
                    headers=headers,
                    user_agent=self.DEFAULT_HEADERS["User-Agent"],
                    max_bytes=MAX_PAGE_BYTES,
                    deadline=remaining,
                    max_redirects=MAX_REDIRECTS,
                    slots=_SCRAPE_SLOTS,
                    lookups=_SCRAPE_LOOKUPS,
                )
            except safe_fetch.UnresolvableHostError as e:
                logger.warning("Scraping URL refused (%s): %r", e.category, url[:200])
                raise ScrapeError(HOST_UNRESOLVED) from None
            except safe_fetch.UnsafeUrlError as e:
                logger.warning("Scraping URL refused (%s): %r", e.category, url[:200])
                raise ScrapeError(URL_REFUSED) from None
            except safe_fetch.ResponseRefusedError as e:
                logger.warning("Scraped page refused (%s): %s; %r", e.category, e, url[:200])
                raise ScrapeError(RESPONSE_REFUSED) from None
            except safe_fetch.FetchTimeoutError:
                logger.warning("Fetch attempt %d timed out: %r", attempt + 1, url[:200])
                failure = TIMED_OUT
                continue
            except safe_fetch.FetchFailedError as e:
                # The cause's type only (R10-F): its text may come from the remote host.
                logger.warning("Fetch attempt %d failed (%s): %r", attempt + 1, type(e.__cause__).__name__, url[:200])
                failure = CONNECTION_FAILED
                continue
            if 200 <= result.status_code < 300:
                return result
            failure = http_status_error(result.status_code)
            logger.warning("Fetch attempt %d answered %s: %r", attempt + 1, failure, url[:200])
            if result.status_code < 500:
                break
        raise ScrapeError(failure)

    async def _read_page(self, page: safe_fetch.FetchResult, config: dict) -> PageReading:
        """
        What the page says, decoded and parsed on this module's threads: decoding 4 MiB takes
        up to 0.14 s of CPU (GB18030), a quarter of a MiB at a time (see
        safe_fetch.FetchResult.text).
        """
        loop = asyncio.get_running_loop()
        try:
            async with asyncio.timeout(PAGE_READ_SECONDS):
                return await loop.run_in_executor(_PAGE_READERS.executor(), self._read_answer_now, page, config)
        except TimeoutError:
            raise ScrapeError(TIMED_OUT) from None

    def _read_answer_now(self, page: safe_fetch.FetchResult, config: dict) -> PageReading:
        return self._read_page_now(page.text(), config, page.url)

    def _read_page_now(self, html: str, config: dict, address: str = "") -> PageReading:
        try:
            soup = parse_page(html)
        except _PageTooLargeError:
            raise ScrapeError(PAGE_TOO_LARGE) from None
        # html.parser gives up on some markup ("<![x"), and int() on a numeric character
        # reference of more than 4,300 digits ("&#1111...;", in text or in a value).
        except (ParserRejectedMarkup, ValueError):
            raise ScrapeError(PAGE_UNREADABLE) from None
        try:
            price, raw_text = self._extract_price_now(soup, config, address)
            if price is None and _amazon_currency(address):
                if soup.find(id=_AMAZON_NOT_ON_SALE):
                    raise ScrapeError(NOT_ON_SALE)
                if soup.find("form", action=_AMAZON_ROBOT_CHECK):
                    raise ScrapeError(ROBOT_CHECK)
            currency = self._currency_of(soup, price, raw_text, address) if price else None
            return PageReading(price, raw_text, self._check_availability(soup, config, address), currency)
        finally:
            take_apart(soup)  # here, not in a collection on whatever thread (see take_apart)

    async def _extract_price(self, soup: BeautifulSoup, config: dict) -> tuple[Decimal | None, str | None]:
        """
        Extract price from parsed HTML.

        Tries methods in order:
        1. Configured CSS selector
        2. JSON-LD structured data
        3. Open Graph meta tags
        4. Common price selectors
        """
        return self._extract_price_now(soup, config)

    def _extract_price_now(
        self, soup: BeautifulSoup, config: dict, address: str = ""
    ) -> tuple[Decimal | None, str | None]:
        raw_text = None

        # Method 1: Configured CSS selector
        if config.get("price_selector"):
            element = _select_configured(soup, config["price_selector"])
            if element:
                price, raw_text = self._price_shown_in(element)
                if price:
                    return price, raw_text

        # Method 2: JSON-LD structured data
        price, raw = self._extract_from_json_ld(soup, address)
        if price:
            return price, raw

        # Method 3: Open Graph / meta tags
        price, raw = self._extract_from_meta(soup)
        if price:
            return price, raw

        # Amazon: of the many prices on its page only the product's own, or none
        if _amazon_currency(address):
            for raw_text in _amazon_price_texts(soup):
                price = self._parse_price(raw_text)
                if price:
                    return price, raw_text
            return None, raw_text

        # Method 4: Common selectors fallback (what each matches, found in one pass)
        common = _CommonMatches(soup)
        for selector in COMMON_PRICE_SELECTORS:
            element = common.first(selector)
            if element:
                # Check for data attribute first
                value = element.get("data-price") or element.get("content")
                if value:
                    price, raw_text = self._parse_price(value, data=True), value
                    shown, shown_text = self._price_shown_in(element) if element.get("data-price") else (None, None)
                    if price and shown and price == shown * 100:  # in cents, as Shopify's Liquid has prices
                        price, raw_text = shown, shown_text
                else:
                    price, raw_text = self._price_shown_in(element)
                if price:
                    return price, raw_text

        return None, raw_text

    def _price_shown_in(self, element: Tag) -> tuple[Decimal | None, str]:
        """The price a visitor reads in an element, and the text it was read from."""
        text = ""
        for text in _price_texts(element):
            price = self._parse_price(text)
            if price:
                return price, text
        return None, text

    def _currency_of(self, soup: BeautifulSoup, price: Decimal, raw_text: str, address: str = "") -> str | None:
        """
        The currency of the price read from `raw_text` (BUG-625): the one written beside it, else
        the one the page declares, for an offer at that price before any other. None when the page
        names none ("$29.99") or several.
        """
        written = currency_in_label(_price_text(raw_text))
        if written:
            return written
        offers = [offer for product in self._json_ld_offers(soup) for offer in product]
        microdata = soup.find(itemprop="priceCurrency")
        for declared in (
            {offer.currency for offer in offers if offer.price == price},
            {currency_code(_meta(soup, "og:price:currency") or _meta(soup, "product:price:currency"))},
            {offer.currency for offer in offers},
            {currency_code(microdata.get("content") or microdata.get_text())} if microdata else set(),
        ):
            declared.discard(None)
            if declared:
                return declared.pop() if len(declared) == 1 else None
        # A sign on Amazon is the marketplace's own ("$", "kr"); any other currency has its code there
        return None if re.search("[A-Z]{3}", _price_text(raw_text)) else _amazon_currency(address)

    def _extract_from_json_ld(self, soup: BeautifulSoup, address: str = "") -> tuple[Decimal | None, str | None]:
        """Extract price from JSON-LD structured data."""
        found = self._offers_of_the_product(soup, address)
        if not found:
            return None, None
        # The LOWEST of several offers (most likely the single product, not a bundle)
        logger.debug("JSON-LD had %d offers, using the lowest", len(found))
        lowest = min(found, key=lambda offer: offer.price)
        return lowest.price, lowest.raw_text

    def _offers_of_the_product(self, soup: BeautifulSoup, address: str) -> list[_Offered]:
        """
        The offers of the first product with a price in the page's JSON-LD. Of its variants only the one that the page's
        address names, if the page has it: a link to the large bag got the price of the small one (BUG-684).
        """
        found = next(self._json_ld_offers(soup), [])
        chosen = _choice_in(address).items()
        if not chosen:
            return found
        return [offer for offer in found if (own := _choice_in(offer.address).items()) and own <= chosen] or found

    def _json_ld_offers(self, soup: BeautifulSoup) -> Iterator[list[_Offered]]:
        """
        The offers with a price of each product in the page's JSON-LD. A script that is not a usable
        Product is skipped, and so is one that would take the scripts read past MAX_JSON_LD_CHARS.
        """
        scripts = soup.find_all("script", type="application/ld+json")
        unread = MAX_JSON_LD_CHARS
        for script in scripts:
            text = script.string
            if text is not None:
                if len(text) > unread:
                    continue
                unread -= len(text)
            try:
                for node in _nodes(json.loads(text)):
                    if not _types(node) & {"Product", "ProductGroup"}:
                        continue
                    found = [offered for offered in map(self._price_of_offer, _offers(node)) if offered]
                    if found:
                        yield found
            # Not JSON (or no text), not the expected shapes (AttributeError, TypeError),
            # numbers too long for int(), nested too deeply: the page's other data may do.
            except (ValueError, KeyError, IndexError, AttributeError, TypeError, RecursionError):
                continue

    def _price_of_offer(self, offer: dict) -> _Offered | None:
        """What a JSON-LD offer says; None when it has no price above 0."""
        for value in _offered_at(offer):
            price = self._parse_price(str(value), data=True) if value else None
            if price:
                return _Offered(
                    price,
                    str(value),
                    _currency_of_offer(offer),
                    _can_be_ordered(offer.get("availability")),
                    offer.get("url") or offer.get("@id"),
                )
        return None

    def _extract_from_meta(self, soup: BeautifulSoup) -> tuple[Decimal | None, str | None]:
        """
        Extract price from meta tags. The amount is written as the store writes its prices (Shopify's
        money_without_currency: "29,99", "1.299"), so it is read with the page's currency beside it.
        """
        for name in ("og:price:amount", "product:price:amount", "price"):
            raw_text = _meta(soup, name)
            if raw_text:
                currency = _meta(soup, "og:price:currency") or _meta(soup, "product:price:currency") or ""
                price = self._parse_price(f"{raw_text} {currency}" if currency.isalpha() else raw_text)
                if price:
                    return price, raw_text

        return None, None

    def _parse_price(self, text: str, *, data: bool = False) -> Decimal | None:
        """
        The price in the first MAX_PRICE_TEXT_CHARACTERS of a text written for people, or with
        `data` for machines (JSON-LD, an attribute): see services/price_text.py.
        """
        if not text or not isinstance(text, str):
            return None

        text = _price_text(text)
        return price_in_data(text) if data else price_in_label(text)

    def _check_availability(self, soup: BeautifulSoup, config: dict, address: str = "") -> bool:
        """
        Whether the product can be bought: by the configured selector, else as the page's data says it, else by the
        words on the page. Those are the last resort: "Sold out" stands on every page of many Shopify themes, hidden
        until it is true, or it is said of another product (BUG-682).
        """
        # Check configured selector
        if config.get("out_of_stock_selector") and _select_configured(soup, config["out_of_stock_selector"]):
            return False

        stated = self._stated_availability(soup, address)
        if stated is not None:
            return stated

        # Amazon says it in one place; "not available" stands on its pages for other reasons too
        if _amazon_currency(address):
            return soup.find(id=_AMAZON_NOT_ON_SALE) is None

        # Common out of stock indicators
        out_of_stock_indicators = [
            "out of stock",
            "sold out",
            "currently unavailable",
            "not available",
            "out-of-stock",
        ]

        page_text = soup.get_text().lower()
        return all(indicator not in page_text for indicator in out_of_stock_indicators)

    def _stated_availability(self, soup: BeautifulSoup, address: str) -> bool | None:
        """What the page's data says; None when it says nothing. Of several variants, one that can be bought is enough."""
        offers = self._offers_of_the_product(soup, address)  # those the price is read from
        microdata = soup.find(itemprop="availability")
        for stated in (
            {offer.can_be_ordered for offer in offers},
            {_can_be_ordered(microdata.get("href") or microdata.get("content") or microdata.get_text())}
            if microdata
            else set(),
            {_can_be_ordered(_meta(soup, "product:availability") or _meta(soup, "og:availability"))},
        ):
            stated.discard(None)
            if stated:
                return True in stated
        return None

    @staticmethod
    def _can_follow(entry: CompetitorPriceHistory, listing: CompetitorProduct, currency: str | None) -> bool:
        """Whether a price the listing's page shows now, in this currency, can be measured against this entry."""
        return entry.scraped_url == listing.competitor_product_url and can_be_compared(currency, entry.currency)

    def create_price_history_record(
        self,
        competitor_product: CompetitorProduct,
        scrape_result: ScrapeResult,
        last_entry: CompetitorPriceHistory | None = None,
    ) -> CompetitorPriceHistory | None:
        """
        Create a price history record if price changed, or the product is back in stock.

        `last_entry` is the newest entry the listing has; None when it has none.

        Returns None if price hasn't changed. A price in another currency than the last one, from another
        page, or too far from it to be a change of the page's price (_validate_price) starts the history
        afresh: the difference between the two amounts means nothing (BUG-625).
        """
        if not scrape_result.success or scrape_result.price is None:
            return None

        new_price = scrape_result.price
        currency = scrape_result.currency or competitor_product.currency
        # What the page showed last. The listing's own price can have been typed in, or found by a search,
        # since then (BUG-836).
        if last_entry is not None:
            old_price = last_entry.new_price if self._can_follow(last_entry, competitor_product, currency) else None
            if old_price and not self._validate_price(new_price, old_price)["valid"]:
                old_price = None  # the last one was misread, and the merchant has entered the right one since
        else:
            old_price = competitor_product.current_price
            # No page has shown that one: the page's own first price begins the history (BUG-1040).
            if competitor_product.last_price_update is None:
                old_price = None
            if not can_be_compared(currency, competitor_product.currency):
                old_price = None
        restocked = not competitor_product.price_available and scrape_result.is_available

        # Skip if price hasn't changed (within small tolerance)
        if old_price is not None and abs(new_price - old_price) < Decimal("0.01") and not restocked:
            return None

        # Calculate change
        change_amount = None
        change_percent = None
        change_type = "initial"

        if old_price is not None and old_price > 0:
            change_amount = new_price - old_price
            change_percent = (change_amount / old_price) * 100
            change_percent = change_percent.quantize(Decimal("0.01"))

            if change_amount > 0:
                change_type = "increase"
            elif change_amount < 0:
                change_type = "decrease"
                # Check if it looks like a promotion (>10% drop)
                if change_percent < Decimal("-10"):
                    change_type = "promotion"

        # Detect restock
        was_available = competitor_product.price_available
        if restocked:
            change_type = "restock"

        return CompetitorPriceHistory(
            competitor_product_id=competitor_product.id,
            old_price=old_price,
            new_price=new_price,
            currency=currency,
            change_amount=change_amount,
            change_percent=change_percent,
            change_type=change_type,
            detected_promotion=(change_type == "promotion"),
            was_available=was_available,
            is_available=scrape_result.is_available,
            scraped_url=competitor_product.competitor_product_url,
            scrape_method="http",
            observed_at=scrape_result.scraped_at,
        )


# Singleton instance
competitor_scraper = CompetitorScraperService()
