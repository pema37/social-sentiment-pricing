"""
What a shop's robots.txt lets the daily look at competitor pages read (services/robots_txt.py, BUG-679).

The rules are those of RFC 9309. The network is a stand-in for core.safe_fetch's fetch: which address is asked for,
and what an answer or its lack means.
"""

import time
from types import SimpleNamespace

import pytest

from core import safe_fetch
from services import robots_txt

SHOP = "https://shop.example"


def allowed(text: str, path: str) -> bool:
    return robots_txt.parse(text).allow(SHOP + path)


def test_the_name_in_the_rules_is_the_one_our_requests_send():
    assert safe_fetch.DEFAULT_USER_AGENT.lower().startswith(robots_txt.OUR_NAME + "/")


@pytest.mark.parametrize(
    ("rules", "path", "may_be_read"),
    [
        ("", "/p/1", True),
        ("Disallow: /", "/p/1", False),
        ("Disallow:", "/p/1", True),
        ("Disallow: /cart", "/p/1", True),
        ("Disallow: /p", "/p/1", False),
        ("Disallow: /P", "/p/1", True),  # a path's capitals count
        ("Disallow: /p/", "/p", True),
        ("Disallow: /", "", False),  # no path is "/"
        # The longest rule decides, wherever it stands; of two as long, the one that allows
        ("Disallow: /\nAllow: /p/", "/p/1", True),
        ("Allow: /p/\nDisallow: /", "/p/1", True),
        ("Allow: /\nDisallow: /p/1", "/p/1", False),
        ("Disallow: /p\nAllow: /p", "/p/1", True),
        ("Allow: /example/page/\nDisallow: /example/page/disallowed.gif", "/example/page/disallowed.gif", False),
        # "*" is anything, also nothing; "$" the end
        ("Disallow: /*/reviews", "/p/1/reviews", False),
        ("Disallow: /*/reviews", "/p/1", True),
        ("Disallow: /p*1", "/p1", False),
        ("Disallow: /*.gif$", "/a.gif", False),
        ("Disallow: /*.gif$", "/a.gif?size=2", True),
        ("Disallow: /*.gif$", "/gif", True),
        ("Disallow: /p/1$", "/p/1", False),
        ("Disallow: /p/1$", "/p/12", True),
        ("Disallow: /ab*bc$", "/abc", True),  # its two parts may not share the "b"
        ("Disallow: /ab*bc$", "/abbc", False),
        ("Disallow: /p/*$", "/p/1", False),
        ("Disallow: *variant=", "/p/1?variant=2", False),
        ("Disallow: /*?*sort=", "/p/1?page=2&sort=price", False),
        ("Disallow: /*?*sort=", "/sort=price", True),
        # The same path, written in two ways (RFC 9309, 2.2.2)
        ("Disallow: /foo/bar/ツ", "/foo/bar/%E3%83%84", False),
        ("Disallow: /foo/bar/%e3%83%84", "/foo/bar/ツ", False),
        ("Disallow: /foo/bar/%62%61%7A", "/foo/bar/baz", False),
        ("Disallow: /foo/bar/baz", "/foo/bar/%62%61%7A", False),
        ("Disallow: /a%2Fb", "/a/b", True),  # an escaped "/" is no "/"
        ("Disallow: /a b", "/a%20b", False),
        # In an address "*" and "$" are only characters
        ("Disallow: /a%2Ab", "/a*b", False),
        ("Disallow: /a$b", "/a$b", False),
        ("Disallow: /a%24", "/a$", False),
        ("Disallow: /abc$", "/abc$", True),
        ("Disallow: /100%", "/100%", False),
        ("Disallow: nothing-of-a-path", "/nothing-of-a-path", True),
    ],
)
def test_a_rule_for_every_robot(rules, path, may_be_read):
    assert allowed(f"User-agent: *\n{rules}\n", path) is may_be_read


def test_our_own_group_counts_and_no_other():
    text = """
User-agent: *
Disallow: /

User-agent: Googlebot
Disallow: /p/

User-agent: ActualPrice
Disallow: /cart
"""
    assert allowed(text, "/p/1")
    assert not allowed(text, "/cart")


@pytest.mark.parametrize("name", ["ACTUALPRICE", "actualprice/2.1", "ActualPrice bot"])
def test_our_name_as_a_shop_can_write_it(name):
    assert not allowed(f"User-agent: {name}\nDisallow: /", "/p/1")


@pytest.mark.parametrize("name", ["ActualPriceBot", "actual", "", "the * robots"])
def test_a_name_that_is_not_ours(name):
    assert allowed(f"User-agent: {name}\nDisallow: /", "/p/1")


def test_a_group_of_our_own_without_rules_forbids_nothing():
    assert allowed("User-agent: *\nDisallow: /\n\nUser-agent: actualprice\n", "/p/1")


def test_groups_with_the_same_name_count_together():
    text = (
        "User-agent: actualprice\nDisallow: /a\n\nUser-agent: x\nDisallow: /b\n\nUser-agent: ActualPrice\nDisallow: /c"
    )
    assert [allowed(text, path) for path in ("/a", "/b", "/c")] == [False, True, False]


def test_several_names_have_the_rules_that_follow_them():
    text = "User-agent: x\n\nSitemap: https://shop.example/s.xml\nUser-agent: actualprice\n# ours too\nDisallow: /a\n"
    assert not allowed(text, "/a")


def test_a_name_after_a_rule_begins_another_group():
    text = "User-agent: actualprice\nDisallow:\nUser-agent: x\nDisallow: /"
    assert allowed(text, "/a")


def test_a_line_that_is_no_rule_does_not_end_a_group():
    text = "User-agent: *\nDisallow: /a\nSitemap: https://shop.example/s.xml\nHost: shop.example\n???\nDisallow: /b"
    assert [allowed(text, path) for path in ("/a", "/b")] == [False, False]


@pytest.mark.parametrize("line_end", ["\n", "\r\n", "\r"])
def test_line_ends_blanks_capitals_comments_and_the_mark_at_the_start(line_end):
    text = line_end.join(["\ufeffUSER-AGENT : * # everybody", "  disallow:/a  # not this", "DISALLOW: /b"])
    assert [allowed(text, path) for path in ("/a", "/b", "/c")] == [False, False, True]


def test_rules_before_any_name_are_nobodys():
    assert allowed("Disallow: /\nUser-agent: *\nDisallow: /a", "/p/1")


@pytest.mark.parametrize(
    ("value", "pause"),
    [("10", 10), ("0.5", 0.5), ("", 0), ("soon", 0), ("-1", 0), ("nan", 0), ("inf", 0), ("1e999", 0)],
)
def test_the_pause_a_shop_asks_for(value, pause):
    text = f"User-agent: actualprice\nCrawl-delay: {value}\nDisallow: /a\n\nUser-agent: *\nCrawl-delay: 99"
    assert robots_txt.parse(text).pause == pause


def test_the_page_of_an_html_answer_forbids_nothing():
    assert allowed("<!DOCTYPE html><html><head><title>Not found</title></head><body>User-agent</body></html>", "/p/1")


def test_a_hostile_file_costs_little():
    """A MiB of rules that fit almost: read, and asked for the longest address a listing can have."""
    rule = "Disallow: /" + "a*" * 40 + "b"
    text = "User-agent: *\n" + "\n".join([rule] * (1024 * 1024 // (len(rule) + 1)))
    began = time.perf_counter()
    assert allowed(text, "/" + "a" * 1000)
    assert time.perf_counter() - began < 10


# ---------------------------------------------------------------------------
# Reading the file
# ---------------------------------------------------------------------------


@pytest.fixture
def shop(monkeypatch):
    """A shop whose robots.txt answers as `shop.answer` says: a status and a body, or an error to raise."""
    state = SimpleNamespace(answer=(200, b""), refused=None, asked=[])

    async def check_url(url):
        if state.refused:
            raise state.refused

    async def fetch(url, **limits):
        state.asked.append((url, limits))
        if isinstance(state.answer, Exception):
            raise state.answer
        return SimpleNamespace(status_code=state.answer[0], content=state.answer[1])

    monkeypatch.setattr(robots_txt.safe_fetch, "check_url", check_url)
    monkeypatch.setattr(robots_txt.safe_fetch, "fetch", fetch)
    return state


@pytest.mark.parametrize(
    ("page", "address"),
    [
        ("https://shop.example/p/1?variant=2", "https://shop.example/robots.txt"),
        ("http://shop.example:8080", "http://shop.example:8080/robots.txt"),
        ("https://me:secret@shop.example/p/1", "https://shop.example/robots.txt"),
    ],
)
async def test_the_file_is_asked_for_at_the_root_of_the_page(shop, page, address):
    shop.answer = (200, b"User-agent: *\nDisallow: /p/")
    rules = await robots_txt.read_rules(page)
    ((url, limits),) = shop.asked
    assert url == address
    assert limits == {"max_bytes": 1024 * 1024, "deadline": 15.0, "max_redirects": 5}
    assert not rules.allow("https://shop.example/p/1")


@pytest.mark.parametrize("status", [300, 401, 403, 404, 410])
async def test_a_shop_without_the_file_allows_everything(shop, status):
    shop.answer = (status, b"User-agent: *\nDisallow: /")
    assert (await robots_txt.read_rules(SHOP)).allow(SHOP + "/p/1")


@pytest.mark.parametrize("status", [429, 500, 503])
async def test_a_shop_that_cannot_answer_now_allows_nothing(shop, status):
    shop.answer = (status, b"")
    with pytest.raises(robots_txt.RobotsTxtError, match="could not be read"):
        await robots_txt.read_rules(SHOP)


@pytest.mark.parametrize(
    "error",
    [
        safe_fetch.FetchTimeoutError("too slow"),
        safe_fetch.FetchFailedError("no connection"),
        safe_fetch.ResponseRefusedError("too large"),
        safe_fetch.UnsafeUrlError("a redirect to a private address"),
    ],
)
async def test_a_file_that_does_not_come_allows_nothing(shop, error):
    shop.answer = error
    with pytest.raises(robots_txt.RobotsTxtError):
        await robots_txt.read_rules(SHOP)


@pytest.mark.parametrize("refusal", [safe_fetch.UnsafeUrlError, safe_fetch.UnresolvableHostError])
async def test_an_address_that_is_refused_is_left_to_the_page(shop, refusal):
    """The page is refused for the same reason, and that is what its listing has to say."""
    shop.refused = refusal("refused")
    assert await robots_txt.read_rules(SHOP) is robots_txt.EVERYTHING
    assert shop.asked == []


async def test_a_file_that_is_not_utf_8_is_read_all_the_same(shop):
    shop.answer = (200, b"# caf\xe9\nUser-agent: *\nDisallow: /p/")
    assert not (await robots_txt.read_rules(SHOP)).allow(SHOP + "/p/1")
