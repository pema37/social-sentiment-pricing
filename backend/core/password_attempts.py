# backend/core/password_attempts.py
"""
Wrong passwords, counted per account: at the sign-in (BUG-728), and where a signed-in user has to give
the current one (BUG-730).

The limit per visitor (AUTH_RATE_LIMIT) does not stop somebody with many addresses, who could go on
guessing one merchant's password for as long as they liked. So the wrong ones are counted per account:
those of each client (CLIENT_LIMIT), and those of all the clients together that the account does not
know (STRANGERS_LIMIT). While a count is full, no password that belongs to it is looked at, right or
wrong. Right passwords and refused requests are not counted.

A client the account knows has the first count only, so that strangers cannot keep the merchant out of
it. It is known after a sign-in, by
  * its browser: a random id in a cookie, signed for the account; or
  * its network, as the limits count it: some browsers keep no cookie of another site, which the API is
    to the frontend, and a program has none.

Counts and known clients hang on the stored password. A new one starts every count anew and makes
strangers of all clients but the one it came from. So whoever knew the old one has nothing left, and
"forgot password" is the way in for a merchant on a new device while strangers use up their count.

Whoever holds a session of the account without knowing its password, a thief or a member of a shop's
staff, could guess it on the pages that ask for the current one: to change the e-mail address or the
password, or to close the account. Those guesses have counts of their own, with the same limits:
guesses at the sign-in must not keep a signed-in owner from a new password.

An address without an account is counted and answered like one with an account, after the same time
(BUG-732). Only in the merchant's own network one thing shows: the network has a count of its own if the
account knows it, so when the strangers' count is full and /login still looks at a password from there,
the account exists.

The counts and the known networks are in the limiter's storage (Redis; in this process while it fails),
under keyed hashes: no e-mail address and no network address can be read from it.
"""

import hashlib
import hmac
import json
import logging
import math
import secrets
import time
from collections.abc import Callable
from typing import TypeVar

from limits import RateLimitItem
from limits import parse as parse_limit

from core.config import settings
from core.rate_limit import limiter
from models.user import User

logger = logging.getLogger(__name__)

T = TypeVar("T")

# The wrong passwords an account takes from one client, and from all strangers together: about a hundred
# an hour, the most that OWASP's ASVS 4.0 allows for one account (2.2.1). One network alone cannot use up
# the second. Whoever holds a session of the account has as many again, for the current password.
CLIENT_LIMIT: str = "10/15minute"
STRANGERS_LIMIT: str = "25/15minute"

# How long an account knows a browser and a network after the last sign-in from there.
BROWSER_KNOWN_SECONDS: int = 180 * 24 * 60 * 60
NETWORK_KNOWN_SECONDS: int = 30 * 24 * 60 * 60
# The networks an account gets to know in a day. Each is a key in Redis for a month, and whoever has an
# account of their own could add as many as they have addresses.
NEW_NETWORKS_LIMIT: str = "10/day"

# The namespaces in the limiter's storage, apart from the limits per visitor.
_WRONG = "wrong-password"
_WRONG_CURRENT = "wrong-current-password"
_KNOWN = "known-network"

# One count, as the limiter's methods take it: the limit, the namespace, the name.
Count = tuple[RateLimitItem, str, str]


def _name(*parts: str) -> str:
    """A keyed hash of `parts`: a name in the storage that does not tell them, and the cookie's signature."""
    text = json.dumps(["password-attempts", *parts])  # escaped, so it takes any text
    return hmac.new(settings.JWT_SECRET_KEY.encode(), text.encode(), hashlib.sha256).hexdigest()[:32]


def _account(user: User) -> str:
    """What the counts and the known clients of an account hang on: the account and its password."""
    return _name("account", str(user.id), user.hashed_password)


def _ask_storage(default: T, question: Callable[[], T]) -> T:
    """
    What the storage answers; `default` while the limiter is switched off, and, with a warning, when
    the storage raises. A sign-in must not depend on it: the limit per visitor holds without. (A Redis
    that fails is not that case: the storage counts in memory then.)
    """
    if not limiter.enabled:
        return default
    try:
        return question()
    except Exception as exc:
        # The type only: the text of a storage's error may hold its URL, password included.
        logger.warning("Wrong passwords could not be counted per account (%s)", type(exc).__name__)
        return default


def counts_for(email: str, user: User | None, network: str, cookie: str | None) -> list[Count]:
    """
    The counts to which a password for `email` belongs, given from `network` by a browser with this
    `cookie` (browser_cookie; "" without one). None: a stranger, even from a network the account knows.
    `email` is the address as it was looked up, `user` its account, if any.
    """
    account = _name("address", email) if user is None else _account(user)
    client_limit = parse_limit(CLIENT_LIMIT)
    if cookie is not None:
        browser, _, signature = cookie.partition(".")
        if hmac.compare_digest(signature.encode(errors="replace"), _name(account, "cookie", browser).encode()):
            return [(client_limit, _WRONG, _name(account, "browser", browser))]
        known = _name(account, "network", network)
        if _ask_storage(0, lambda: limiter.limiter.storage.get(f"{_KNOWN}/{known}")) > 0:
            return [(client_limit, _WRONG, known)]
    return [
        (client_limit, _WRONG, _name(account, "stranger", network)),
        (parse_limit(STRANGERS_LIMIT), _WRONG, _name(account, "strangers")),
    ]


def counts_for_current_password(user: User, network: str) -> list[Count]:
    """
    The same for the current password that the signed-in `user` gives from `network`. Whom the account
    knows, the network alone says there: the browser's cookie goes to the sign-in only.
    """
    return [(limit, _WRONG_CURRENT, name) for limit, _, name in counts_for(user.email, user, network, "")]


def seconds_to_wait(counts: list[Count]) -> int:
    """How long no password is looked at because one of `counts` is full; 0 when none is."""

    def ask() -> int:
        strategy = limiter.limiter
        ends = [strategy.get_window_stats(*count).reset_time for count in counts if not strategy.test(*count)]
        return max(1, math.ceil(max(ends) - time.time())) if ends else 0

    return _ask_storage(0, ask)


def count_wrong_password(counts: list[Count], user: User | None) -> None:
    """Count a wrong password. The log names the account, if there is one, when that fills a count."""

    def ask() -> bool:
        strategy = limiter.limiter
        for count in counts:
            strategy.hit(*count)
        return all(strategy.test(*count) for count in counts)

    if not _ask_storage(True, ask) and user is not None:
        what = "sign-ins" if counts[0][1] == _WRONG else "changes that need the current one"
        logger.warning("Too many wrong passwords for user %s: %s are refused for a while", user.id, what)


def browser_cookie(user: User) -> str:
    """The cookie by which the account knows a browser from now on: a new random id and its signature."""
    browser = secrets.token_urlsafe(16)
    return f"{browser}.{_name(_account(user), 'cookie', browser)}"


def remember_network(user: User, network: str, *, always: bool = False) -> None:
    """
    The account knows `network` from now on, for NETWORK_KNOWN_SECONDS. Not when it got to know
    NEW_NETWORKS_LIMIT others today, but for `always`: after a reset, which takes an e-mailed link.
    """
    key = f"{_KNOWN}/{_name(_account(user), 'network', network)}"

    def ask() -> None:
        storage = limiter.limiter.storage
        new_networks = parse_limit(NEW_NETWORKS_LIMIT), _KNOWN, str(user.id)
        if always or storage.get(key) or limiter.limiter.hit(*new_networks):
            storage.clear(key)  # its time starts anew: a counter keeps the end it was made with
            storage.incr(key, NETWORK_KNOWN_SECONDS)

    _ask_storage(None, ask)
