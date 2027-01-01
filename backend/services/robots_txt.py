# backend/services/robots_txt.py

"""
What a shop asks of robots: its robots.txt, read as RFC 9309 says (BUG-679, 2026-12-31).

The job that reads the linked competitor pages by itself (workers/tasks/competitor_tasks.py) keeps to it. A
merchant's click on "Refresh price" does not ask: it is a person's request for one page.

Not urllib.robotparser: that of Python 3.11 takes "*" and "$" in a path for ordinary characters, lets the first
rule that fits decide instead of the longest, and fetches the file past core.safe_fetch.
"""

import logging
import re
from dataclasses import dataclass
from math import isfinite
from urllib.parse import quote, urlsplit

from core import safe_fetch

logger = logging.getLogger(__name__)

# What a "User-agent:" line calls us: the name in safe_fetch.DEFAULT_USER_AGENT, which our requests send.
OUR_NAME = "actualprice"
MAX_FILE_BYTES = 1024 * 1024  # the RFC asks for 500 KiB at least
MAX_REDIRECTS = 5
SECONDS = 15.0  # for the file, every redirect included

NOT_READABLE = "The shop's rules for robots (robots.txt) could not be read"

_NAME = re.compile(r"[A-Za-z_-]+")
_LINE_END = re.compile(r"\r\n?|\n")
_ESCAPE = re.compile(r"%([0-9A-Fa-f]{2})")
_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_KEPT = "!\"#$%&'()*+,/:;<=>?@[\\]^`{|}"  # with the unreserved ones, all of printable ASCII


class RobotsTxtError(Exception):
    """The rules could not be read now: until they can be, no page of the shop may be (RFC 9309, 2.3.1.4)."""


def _spelled_one_way(path: str) -> str:
    """The path with everything that is not ASCII escaped, and letters, digits, "-", ".", "_" and "~" not."""

    def spelled(escape: re.Match) -> str:
        character = chr(int(escape[1], 16))
        return character if character in _UNRESERVED else escape[0].upper()

    return quote(_ESCAPE.sub(spelled, path), safe=_KEPT, errors="replace")


@dataclass(frozen=True)
class _Rule:
    allow: bool
    size: int
    parts: tuple[str, ...]  # of the path, between its "*"
    to_the_end: bool  # it ends in "$"

    @classmethod
    def of(cls, allow: bool, pattern: str) -> "_Rule":
        pattern = _spelled_one_way(pattern)
        path = pattern.removesuffix("$")
        return cls(allow, len(pattern), tuple(path.replace("$", "%24").split("*")), path != pattern)

    def fits(self, path: str) -> bool:
        """Whether the rule is about this path. Each part is looked for once, so a long rule costs no more than its length."""
        first, *others = self.parts
        if not path.startswith(first):
            return False
        at = len(first)
        if not others:
            return at == len(path) or not self.to_the_end
        last = others.pop() if self.to_the_end else ""
        for part in others:
            found = path.find(part, at)
            if found < 0:
                return False
            at = found + len(part)
        return len(path) - at >= len(last) and path.endswith(last)


@dataclass(frozen=True)
class Rules:
    """What a robots.txt says to us."""

    rules: tuple[_Rule, ...] = ()  # the one that decides first
    pause: float = 0.0  # seconds between two requests: "Crawl-delay", which is not in the RFC, but many files have it

    def allow(self, url: str) -> bool:
        """The longest rule that fits decides; of two as long, the one that allows. Without one the page may be read."""
        if not self.rules:
            return True
        parts = urlsplit(url)
        path = _spelled_one_way((parts.path or "/") + (f"?{parts.query}" if parts.query else ""))
        path = path.replace("*", "%2A").replace("$", "%24")  # these have a meaning in a rule only
        rule = next((rule for rule in self.rules if rule.fits(path)), None)
        return rule is None or rule.allow


EVERYTHING = Rules()


class _Group:
    def __init__(self) -> None:
        self.rules: list[_Rule] = []
        self.pause = 0.0
        self.named = False


def parse(text: str) -> Rules:
    """
    The rules of the groups that name us, together; without such a group, those for every robot ("*").

    A group is one or more "User-agent:" lines and the rules after them. A line that is neither (a "Sitemap:", a typing
    mistake) does not end it.
    """
    ours, everyones = _Group(), _Group()
    group: list[_Group] = []
    has_rules = False
    for line in _LINE_END.split(text.removeprefix("\ufeff")):
        key, _, value = line.partition("#")[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if has_rules:
                group, has_rules = [], False
            name = _NAME.match(value)
            if value.split()[:1] == ["*"]:
                group.append(everyones)
            elif name and name[0].lower() == OUR_NAME:
                ours.named = True
                group.append(ours)
        elif key in ("allow", "disallow"):
            has_rules = True
            if value and group:  # an empty one forbids nothing
                rule = _Rule.of(key == "allow", value)
                for each in group:
                    each.rules.append(rule)
        elif key == "crawl-delay":
            for each in group:
                each.pause = _seconds(value)
    chosen = ours if ours.named else everyones
    return Rules(tuple(sorted(chosen.rules, key=lambda rule: (-rule.size, not rule.allow))), chosen.pause)


def _seconds(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError:
        return 0.0
    return seconds if isfinite(seconds) and seconds > 0 else 0.0


async def read_rules(page_url: str) -> Rules:
    """
    The rules of the shop that a page is on. Raises RobotsTxtError when they cannot be read now.

    A shop without the file (any answer from 300 to 499 but 429) has none. Nor has an address that safe_fetch refuses,
    a private one or a name that does not resolve: the page is refused for the same reason, and that is what to report.
    """
    parts = urlsplit(page_url)
    address = f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}/robots.txt"
    try:
        await safe_fetch.check_url(address)
    except safe_fetch.UnsafeUrlError:
        return EVERYTHING
    try:
        answer = await safe_fetch.fetch(
            address, max_bytes=MAX_FILE_BYTES, deadline=SECONDS, max_redirects=MAX_REDIRECTS
        )
    except safe_fetch.SafeFetchError as error:
        logger.info("robots.txt not read (%s): %r", error.category, address[:200])
        raise RobotsTxtError(NOT_READABLE) from None
    if answer.status_code == 429 or answer.status_code >= 500:
        logger.info("robots.txt not read (HTTP %d): %r", answer.status_code, address[:200])
        raise RobotsTxtError(NOT_READABLE)
    if not 200 <= answer.status_code < 300:
        return EVERYTHING
    return parse(answer.content.decode("utf-8", "replace"))
