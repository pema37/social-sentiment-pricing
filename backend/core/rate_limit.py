# backend/core/rate_limit.py
"""
Rate limiting configuration for API endpoints.
Uses slowapi with Redis backend for distributed rate limiting.

FIX (2026-01-24): Added explicit type annotations for Limiter to fix Pylance warnings.
FIX (2026-03-29): AP-033 — Close Redis test connection after ping.
Previously the test Redis client `r` was created, pinged, and then abandoned
without calling r.close(). Each app startup leaked one connection from the
connection pool. Fixed: call r.close() in a finally block after the ping.
NEW (2026-12-11, BUG-352): reset_mail_quota_ok, at most three password-reset e-mails in
half an hour per address (an hour until 2026-12-30), counted in the limiter's storage under a
keyed hash of the address.
NEW (2026-12-15): AI budgets per signed-in user (charge_ai_pipeline, charge_ai_call,
grant_ai_calls), counted in the limiter's storage under the user's id. See the section below.
FIX (2026-12-21): the AI budgets count moving windows. As fixed windows, which start at a
user's first unit, they let a user spend a window's figure at the end of one window and
again at the start of the next: twice the hourly figure within an hour.

FIX (2026-12-21): check_ai_call_budget answers 429 for a spent call budget without counting a
call. The trend analyses read the account's data, nearly all of it with no LIMIT, before they
count the call (right before they ask the model): with the budget spent, every request
repeated those reads before its 429.

FIX (2026-12-23, BUG-713): the limits and the AI budgets are counted in memory, per worker, while
Redis fails (RedisOrMemoryStorage). When it was lost after the start, every route with a limit
answered 500, sign-in included; when it took connections but never answered, it held the whole
API process.

FIX (2026-12-24, BUG-708): the limiter's default, 100 requests a minute per client address and URL
path, applies to every HTTP route without a limit of its own: main.py installs SlowAPIMiddleware,
without which slowapi ignores default_limits. @limiter.exempt leaves a route out.

FIX (2026-12-29, BUG-1109): the limits count the visitor's address, which Railway's edge writes in
X-Real-IP (get_client_ip). They counted the last entry of X-Forwarded-For, on Railway a proxy in
front of the app, so all visitors shared every limit.
"""

import hashlib
import hmac
import ipaddress
import logging
import math
import time
from collections.abc import Callable
from typing import Any, TypeVar, cast
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from limits import parse as parse_limit
from limits import parse_many as parse_limits
from limits.storage import MemoryStorage, MovingWindowSupport, RedisStorage, Storage
from limits.strategies import MovingWindowRateLimiter
from slowapi import Limiter
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from core.ai_spend import account_ai_spend_left, ai_spend_left, seconds_left_today, set_ai_account
from core.config import settings

logger = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])
T = TypeVar("T")

# How long a Redis client of the limits waits for a connection (to each address of the host; its
# name is looked up before that), and for each answer. The clients are synchronous: while one
# waits, the whole API process waits with it. So the time is short, and a slow Redis is left too.
REDIS_TIMEOUT_SECONDS: float = 0.25
# How long a Redis that failed is not asked again: one that hangs costs the timeout each time.
REDIS_RETRY_SECONDS: float = 30.0


# An IPv6 subscriber is given a /64 at least and may use any address in it: counted per address,
# such a visitor could have a new count for every request.
IPV6_CLIENT_PREFIX = 64
# What stands for the address of a Cloudflare Worker, whichever it is (see get_client_ip).
CLOUDFLARE_WORKERS = "cloudflare-workers"


def parse_address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """The IP address that `text` is, an IPv4-mapped IPv6 address as IPv4; None when it is none."""
    try:
        address = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def get_client_ip(request: Request) -> str:
    """
    The visitor's address.

    Railway's edge, in front of the API, writes it in X-Real-IP, in place of whatever the visitor
    sent under that name. X-Forwarded-For also names proxies of Railway's, and Forwarded arrives
    as the visitor wrote it: neither is read. Nor does the peer's address say anything: Railway
    promises no range for the one its edge connects from. It is counted when the header does not
    hold exactly one address, as on a developer's machine.

    A Cloudflare Worker is no visitor with an address: from Cloudflare's network the edge takes the
    address in CF-Connecting-IP, and a Worker writes there what it likes. CF-Worker, which
    Cloudflare adds to a Worker's requests, tells them apart: all Workers are counted as one.

    So every limit rests on that edge. Where a request can reach the API around it (a TCP proxy
    on the service, another host), its sender can write any address there (BUG-083).
    """
    if "CF-Worker" in request.headers:
        return CLOUDFLARE_WORKERS
    fields = request.headers.getlist("X-Real-IP")
    visitor = parse_address(fields[0]) if len(fields) == 1 else None
    return get_remote_address(request) if visitor is None else str(visitor)


def client_network(address: str) -> str:
    """What a limit counts as one visitor: an IPv4 address, or the /64 an IPv6 address belongs to."""
    parsed = parse_address(address)
    if parsed is None:
        return address
    if parsed.version == 6:
        return str(ipaddress.IPv6Network((int(parsed), IPV6_CLIENT_PREFIX), strict=False))
    return str(parsed)


def get_client_key(request: Request) -> str:
    """The limiter's key: the visitor, whatever address of its network it uses."""
    return client_network(get_client_ip(request))


class RedisOrMemoryStorage(Storage, MovingWindowSupport):
    """
    The storage of the limiter: counts in Redis, and in this process while Redis fails.

    A count that Redis refuses, or does not answer in time, is made in memory instead, and so is
    every count of the next REDIS_RETRY_SECONDS. The first one after them asks Redis again.
    Neither side knows what the other has counted: around a failure, a client can use a limit
    twice, or three times when Redis comes back empty.

    slowapi has a fallback of its own (in_memory_fallback_enabled), which goes back as soon as
    Redis answers a PING. While its writes are paused, for a failover, Redis answers a PING but
    no count: slowapi asks it again every second, and with a time limit of a second over and over
    within one request, which holds the API until the pause is over.
    """

    STORAGE_SCHEME = ["redis-or-memory"]

    def __init__(self, uri: str | None = None, wrap_exceptions: bool = False, *, redis_url: str) -> None:
        super().__init__(uri, wrap_exceptions)
        self._redis = RedisStorage(
            redis_url,
            socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
            socket_timeout=REDIS_TIMEOUT_SECONDS,
        )
        self._memory = MemoryStorage()
        self._retry_at = 0.0  # on time.monotonic()'s clock

    def _on_either(self, ask: Callable[[RedisStorage | MemoryStorage], T]) -> T:
        if time.monotonic() >= self._retry_at:
            try:
                return ask(self._redis)
            except Exception as exc:
                # The type only: the error's text can name the host.
                logger.warning(
                    "Redis failed under a rate limit (%s): counting in memory for %.0f seconds",
                    type(exc).__name__,
                    REDIS_RETRY_SECONDS,
                )
                self._retry_at = time.monotonic() + REDIS_RETRY_SECONDS
                # The next try connects anew: after a failover the host's name leads elsewhere.
                self._redis.storage.close()
        return ask(self._memory)

    def incr(self, key: str, expiry: int, amount: int = 1) -> int:
        return self._on_either(lambda storage: storage.incr(key, expiry, amount))

    def get(self, key: str) -> int:
        return self._on_either(lambda storage: storage.get(key))

    def get_expiry(self, key: str) -> float:
        return self._on_either(lambda storage: storage.get_expiry(key))

    def acquire_entry(self, key: str, limit: int, expiry: int, amount: int = 1) -> bool:
        return self._on_either(lambda storage: storage.acquire_entry(key, limit, expiry, amount))

    def get_moving_window(self, key: str, limit: int, expiry: int) -> tuple[float, int]:
        return self._on_either(lambda storage: storage.get_moving_window(key, limit, expiry))

    def clear(self, key: str) -> None:
        self._on_either(lambda storage: storage.clear(key))

    def take_back_newest(self, key: str) -> None:
        self._on_either(lambda storage: _take_back_newest(storage, key))

    def reset(self) -> int | None:
        return self._on_either(lambda storage: storage.reset())

    def check(self) -> bool:
        return True  # memory always counts

    @property
    def base_exceptions(self) -> type[Exception]:
        return Exception


def _create_limiter() -> Limiter:
    """
    Create rate limiter with Redis if available, otherwise memory.
    Tests the Redis connection before using it.
    """
    redis_url = settings.REDIS_URL

    if redis_url and "localhost" not in redis_url and "127.0.0.1" not in redis_url:
        try:
            import redis

            # AP-033: Use a context variable so we can close it in finally.
            # socket_timeout: a Redis that takes the connection and never answers held the start.
            r = redis.from_url(redis_url, socket_connect_timeout=2, socket_timeout=2)
            try:
                r.ping()
            finally:
                # AP-033: Always close the test connection — previously leaked.
                # Without this, each app restart consumed one connection from
                # the pool and never returned it.
                r.close()

            logger.info("Rate limiter initialized with Redis backend")
            return Limiter(
                key_func=get_client_key,
                storage_uri="redis-or-memory://",
                storage_options={"redis_url": redis_url},
                strategy="fixed-window",
                default_limits=["100/minute"],
            )
        except Exception as e:
            # The type only: the error's text can name the host, or a part of a URL it cannot read.
            logger.warning(
                "Redis connection failed for rate limiter, falling back to in-memory storage. "
                "Rate limiting will not be shared across workers. Error: %s",
                type(e).__name__,
            )

    logger.warning("Rate limiter initialized with in-memory backend — rate limits are per-worker and reset on restart")
    return Limiter(
        key_func=get_client_key,
        storage_uri="memory://",
        strategy="fixed-window",
        default_limits=["100/minute"],
    )


limiter: Limiter = _create_limiter()


def rate_limit(limit_string: str) -> Callable[[F], F]:
    """
    Typed rate limit decorator.

    Usage:
        @rate_limit(WRITE_RATE_LIMIT)
        async def my_endpoint(request: Request, ...):
            ...
    """

    def decorator(func: F) -> F:
        return cast("F", limiter.limit(limit_string)(func))

    return decorator


# What a caller over a limit is told, by slowapi's limits and by the AI budgets alike.
RATE_LIMITED_MESSAGE = "Too many requests. Please try again later."


def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """Custom handler for rate limit exceeded errors."""
    return JSONResponse(
        status_code=429,
        content={"detail": RATE_LIMITED_MESSAGE},
        headers={"Retry-After": "60"},
    )


# ───────────────────── Rate Limit Tiers ───────────────────── #

AUTH_RATE_LIMIT: str = "5/minute"
REGISTER_RATE_LIMIT: str = "3/minute"
PASSWORD_RESET_RATE_LIMIT: str = "3/minute"
# Per address, not per client: see reset_mail_quota_ok.
PASSWORD_RESET_MAIL_LIMIT: str = "3 per 30 minute"

WRITE_RATE_LIMIT: str = "30/minute"
BULK_RATE_LIMIT: str = "10/minute"

READ_RATE_LIMIT: str = "100/minute"
# A list that a page reads whole, one request per 100 rows (frontend/lib/api/all-pages.ts): a page
# that offers 5,000 products to choose from asks 50 times.
LIST_RATE_LIMIT: str = "600/minute"

ANALYSIS_RATE_LIMIT: str = "20/minute"
EXPORT_RATE_LIMIT: str = "5/minute"

WEBHOOK_RATE_LIMIT: str = "200/minute"


# ───────────────────── Password-reset e-mails per address ───────────────────── #

# The namespace of the quota's counters in the limiter's storage, apart from the IP limits.
_RESET_MAIL_SCOPE = "pwreset-mail"


def reset_mail_quota_ok(email: str) -> bool:
    """
    Count one password-reset e-mail for `email` (lower-cased by the caller) and say whether it
    is within PASSWORD_RESET_MAIL_LIMIT: three in half an hour per address, whichever clients ask.
    The IP limit of POST /auth/forgot-password alone would let a caller with many addresses flood
    one inbox. As long as a link lives (30 minutes), so that somebody else cannot keep the owner from
    a reset: whoever has used up the three has put a link that works in the owner's inbox.

    The counter lives in the limiter's storage (Redis when it is reachable, so shared by every
    worker), under an HMAC-SHA256 of the address keyed with the JWT secret: never the address
    itself, and not a plain hash that a list of addresses could be matched against.

    Fails closed: when the counter cannot be read or written, False (no e-mail; the route's
    answer is the same). A Redis that fails is not that case: the storage counts in memory then.
    The warning names the exception's class only: the message of a storage error may hold its
    URL, password included.
    """
    try:
        key = hmac.new(
            settings.JWT_SECRET_KEY.encode(),
            b"password-reset-mail\x00" + email.encode(),
            hashlib.sha256,
        ).hexdigest()[:32]
        return bool(limiter.limiter.hit(parse_limit(PASSWORD_RESET_MAIL_LIMIT), _RESET_MAIL_SCOPE, key))
    except Exception as exc:
        logger.warning("Password reset e-mail quota could not be checked (%s): no e-mail is sent", type(exc).__name__)
        return False


# ───────────────────── E-mails that confirm an address (BUG-914) ───────────────────── #

# What a confirmation e-mail is counted against.
CONFIRMATION_MAIL_LIMIT: str = "3/hour;5/day"  # one account to one mailbox: nobody else can use these up
CONFIRMATION_MAILBOX_LIMIT: str = "10/day"  # to one mailbox, whoever asks
CONFIRMATION_ACCOUNT_LIMIT: str = "10/day"  # of one account, whatever addresses it takes
CONFIRMATION_CLIENT_LIMIT: str = "10/hour"  # at the request of one client
# All together. The SendGrid plan sends 100 e-mails a day (services/notification/email_service.py), and
# password resets and alerts need room too. To be raised with the plan.
CONFIRMATION_MAILS_PER_DAY: str = "60/day"
# Per account: the confirmation e-mail that goes out in place of an alert e-mail, and how often it is tried
# while none goes out.
CONFIRMATION_REMINDER_LIMIT: str = "1 per 7 day"
CONFIRMATION_REMINDER_TRIES: str = "10/day"
# The notice to the old address after a change: to one address, and of one account.
CHANGE_NOTICE_LIMIT: str = "3/hour;5/day"
CHANGE_NOTICE_ACCOUNT_LIMIT: str = "5/day"

_CONFIRMATION_MAIL_SCOPE = "confirm-mail"
_CONFIRMATION_REMINDER_SCOPE = "confirm-reminder"
_CHANGE_NOTICE_SCOPE = "change-notice"


def mailbox_of(address: str) -> str:
    """The mailbox behind an address, for counting only: a "+tag", and at Gmail a dot, changes nothing."""
    name, _, domain = address.lower().rpartition("@")
    name = name.partition("+")[0] or name
    if domain in ("gmail.com", "googlemail.com"):
        name, domain = name.replace(".", ""), "gmail.com"
    return f"{name}@{domain}"


def _mail_key(purpose: bytes, address: str) -> str:
    """An address as a counter names it: see reset_mail_quota_ok."""
    message = purpose + b"\x00" + address.encode()
    return hmac.new(settings.JWT_SECRET_KEY.encode(), message, hashlib.sha256).hexdigest()[:32]


def _count_mail(*counts: tuple[str, str, str]) -> bool:
    """Count one e-mail under each (limits, scope, key); under none when one of them has no room for it (BUG-840)."""
    counter, counted = _budget_counter(), []
    for limits, scope, key in counts:
        for window in parse_limits(limits):
            if not counter.hit(window, scope, key):
                for entry in counted:
                    _take_back_newest(counter.storage, entry)
                return False
            counted.append(window.key_for(scope, key))
    return True


def _take_back_newest(storage: Storage, key: str) -> None:
    """Remove the newest entry of a moving window. The limits package can only clear a window."""
    if isinstance(storage, RedisOrMemoryStorage):
        storage.take_back_newest(key)
    elif isinstance(storage, RedisStorage):
        storage.storage.lpop(storage.prefixed_key(key))
    elif isinstance(storage, MemoryStorage):
        with storage.locks[key]:
            del storage.events.get(key, [])[:1]


def _confirmation_mail_counts(account_id: UUID, address: str) -> tuple[tuple[str, str, str], ...]:
    """What a confirmation e-mail is counted under, whoever asks for it: (limits, scope, key) of each."""
    mailbox = _mail_key(b"confirmation-mail", mailbox_of(address))
    return (
        (CONFIRMATION_MAIL_LIMIT, _CONFIRMATION_MAIL_SCOPE, f"{account_id}-{mailbox}"),
        (CONFIRMATION_MAILBOX_LIMIT, f"{_CONFIRMATION_MAIL_SCOPE}-mailbox", mailbox),
        (CONFIRMATION_ACCOUNT_LIMIT, f"{_CONFIRMATION_MAIL_SCOPE}-account", str(account_id)),
        (CONFIRMATION_MAILS_PER_DAY, f"{_CONFIRMATION_MAIL_SCOPE}-all", "all"),
    )


def confirmation_mail_quota_ok(account_id: UUID, address: str, client: str | None = None) -> bool:
    """
    Count one confirmation e-mail and say whether it is within every limit above. `client` is the
    visitor who asked for it (get_client_key), None when the app sends it by itself.

    As reset_mail_quota_ok (a keyed hash of the address, fails closed), but in moving windows, like
    the AI budgets: a fixed hour lets three out at its end and three more at the start of the next.
    """
    try:
        return _count_mail(
            *_confirmation_mail_counts(account_id, address),
            *([(CONFIRMATION_CLIENT_LIMIT, f"{_CONFIRMATION_MAIL_SCOPE}-client", client)] if client else []),
        )
    except Exception as exc:
        logger.warning("Confirmation e-mail quota could not be checked (%s): no e-mail is sent", type(exc).__name__)
        return False


def take_back_confirmation_mail(account_id: UUID, address: str) -> None:
    """
    The e-mail counted last never left: the limits have room for another one (BUG-840).

    SendGrid refuses some addresses for good, and nobody can have it asked about one without end: the e-mail
    stays counted for the visitor who asked for it, and a reminder, for which nobody asked, under
    CONFIRMATION_REMINDER_TRIES. When the counting has moved between Redis and memory since, the entry that goes
    is another e-mail's, and one more can leave than the limits say.
    """
    try:
        for limits, scope, key in _confirmation_mail_counts(account_id, address):
            for window in parse_limits(limits):
                _take_back_newest(_budget_counter().storage, window.key_for(scope, key))
    except Exception as exc:
        logger.warning("Confirmation e-mail could not be taken back (%s)", type(exc).__name__)


def change_notice_quota_ok(account_id: UUID, old_address: str) -> bool:
    """
    Count one notice to the old address of an account and say whether it may go out.

    The notice that matters is the one to the owner of an account somebody else has taken over. So the
    count is of the address as it is written: only the account that holds it can have used it up,
    where another spelling of the mailbox would do for any account. And it fails open.
    """
    try:
        return _count_mail(
            (CHANGE_NOTICE_LIMIT, _CHANGE_NOTICE_SCOPE, _mail_key(b"change-notice", old_address.lower())),
            (CHANGE_NOTICE_ACCOUNT_LIMIT, f"{_CHANGE_NOTICE_SCOPE}-account", str(account_id)),
        )
    except Exception as exc:
        logger.warning("E-mail change notice could not be counted (%s): it is sent", type(exc).__name__)
        return True


def confirmation_reminder_ok(account_id: UUID) -> bool:
    """Count one reminder for the account and say whether it is within the two limits of reminders. Fails closed."""
    try:
        return _count_mail(
            (CONFIRMATION_REMINDER_LIMIT, _CONFIRMATION_REMINDER_SCOPE, str(account_id)),
            (CONFIRMATION_REMINDER_TRIES, f"{_CONFIRMATION_REMINDER_SCOPE}-tries", str(account_id)),
        )
    except Exception as exc:
        logger.warning("Confirmation reminder could not be counted (%s): none is sent", type(exc).__name__)
        return False


def take_back_confirmation_reminder(account_id: UUID) -> None:
    """The reminder counted last was not sent: the account may get one again. The try stays counted."""
    try:
        limit = parse_limit(CONFIRMATION_REMINDER_LIMIT)
        _budget_counter().clear(limit, _CONFIRMATION_REMINDER_SCOPE, str(account_id))
    except Exception as exc:
        logger.warning("Confirmation reminder could not be taken back (%s)", type(exc).__name__)


# ───────────────────── AI budgets per signed-in user ───────────────────── #

# What one signed-in user can make the AI providers do, from any address and through any
# route. The slowapi tiers above cannot say that. Their counters are per client address, and
# per URL path (slowapi's key_style "url"): a route with a path parameter, such as
# /products/{id}/price-suggestion, keeps a separate counter for every value of it.
#
# A route counts against a budget after its own validation and before its first model call:
#   charge_ai_pipeline(user.id)  one multi-agent run; 429 when the budget is spent
#   charge_ai_call(user.id)      one model call; 429 when the budget is spent
#   grant_ai_calls(user.id, n)   how many of n model calls may be made now, for a route that
#                                has an answer without the model for the rest
#   check_ai_call_budget(user.id)
#                                429 when the call budget is spent, counting nothing: for a
#                                route that reads data before it knows whether it will ask the
#                                model, and counts the call (charge_ai_call) only then
# A counted call can become two paid ones: Gemini gives an answer that cannot be used, and OpenAI is
# asked. services/ai_generator.py then counts the second for the same user (core/ai_payer.py).
# A budget bounds what one account asks for. What the answers cost is counted apart, for each account and for
# all together (core/ai_spend.py, BUG-709): an account that has used up half of the day's total gets nothing
# more from either budget until midnight UTC.

# A multi-agent run: three or more model calls for one request, some with an image, tools or
# a paid web search.
AI_PIPELINE_RATE_LIMIT: str = "5/minute;40/hour"
# A single model call: a chat turn, a summary, an explanation, one text's sentiment.
AI_CALL_RATE_LIMIT: str = "30/minute;300/hour"
# One search for competitors' offers (BUG-715): a request to every search provider that is set
# up, one of them paid per search (SerpAPI). A bulk match makes one for each of its products,
# 20 at most.
COMPETITOR_SEARCH_RATE_LIMIT: str = "40/minute;100/hour;200/day"

# The budgets' namespaces in the limiter's storage, apart from the limits per address.
_AI_PIPELINE_SCOPE = "ai-pipeline"
_AI_CALL_SCOPE = "ai-call"
_COMPETITOR_SEARCH_SCOPE = "competitor-search"
_AI_SCOPES = (_AI_PIPELINE_SCOPE, _AI_CALL_SCOPE)


def _budget_counter() -> MovingWindowRateLimiter:
    """The budgets' counter: moving windows, on the storage of the limiter's current strategy."""
    return MovingWindowRateLimiter(limiter.limiter.storage)


def _grant(limit_string: str, scope: str, user_id: UUID | str, wanted: int) -> tuple[int, int]:
    """
    Count up to `wanted` units against the user's budget `scope`, in every window of
    `limit_string`. Returns (granted, retry_after): granted is 0 to `wanted`, never more than
    the window with the least left; retry_after is 0 when all of `wanted` was granted, else
    the seconds until the oldest unit of the window that ran short leaves it.

    The counters are moving windows in the limiter's storage (Redis when it is reachable, so
    shared by every worker): a window holds the units of the last minute, or of the last
    hour, so no stretch of that length holds more than the window's figure, except around a
    failure of Redis (see RedisOrMemoryStorage). Each unit is a timestamp in the storage until
    it leaves its window. (slowapi's limits per address use fixed windows, which start at a
    caller's first request and let the caller spend a window's figure at its end and again at
    the start of the next.) The shortest window is counted first, and a unit it refuses is not
    counted in the longer ones: asking again during a spent minute does not use up the hour.
    Two requests that read the same remainder at the same moment are both offered it; the one
    counted second then gets nothing.

    In memory (one per worker, when Redis cannot be reached at the start or fails later), limits
    keeps a window's key after its last unit has left it, emptied, until the worker restarts: a
    few hundred bytes per window of each user who has used a budget. What was counted there while
    Redis failed stays, units included, until something is counted in memory again.

    Everything is granted while the limiter is switched off (limiter.enabled, as for slowapi's
    own limits). Otherwise it fails closed: when a counter cannot be read or written, nothing
    is granted. A Redis that fails is not that case: the storage counts in memory then. The
    warning names the exception's class only: the message of a storage error may hold its URL,
    password included.
    """
    if wanted <= 0:
        return 0, 0
    if not limiter.enabled:
        return wanted, 0
    key = f"user:{user_id}"
    try:
        if scope in _AI_SCOPES:
            set_ai_account(user_id)
            if not account_ai_spend_left(user_id):
                return 0, seconds_left_today()
        strategy = _budget_counter()
        windows = sorted(parse_limits(limit_string), key=lambda window: window.get_expiry())
        if wanted == 1:
            granted = 1 if all(strategy.hit(window, key, scope) for window in windows) else 0
        else:
            left = min(strategy.get_window_stats(window, key, scope).remaining for window in windows)
            granted = min(wanted, left)
            if granted > 0 and not all(strategy.hit(window, key, scope, cost=granted) for window in windows):
                granted = 0
        if granted == wanted:
            return granted, 0
        now = time.time()
        waits = [
            stats.reset_time - now
            for stats in (strategy.get_window_stats(window, key, scope) for window in windows)
            if stats.remaining < wanted - granted
        ]
        return granted, max(1, math.ceil(max(waits, default=1)))
    except Exception as exc:
        logger.warning("AI budget could not be checked (%s): nothing is granted", type(exc).__name__)
        return 0, 60


def _refusal(retry_after: int) -> HTTPException:
    """The 429 of a spent budget."""
    return HTTPException(
        status_code=429,
        detail=RATE_LIMITED_MESSAGE,
        headers={"Retry-After": str(retry_after)},
    )


def _charge(limit_string: str, scope: str, user_id: UUID | str) -> None:
    """Count one unit against the user's budget: 429 with Retry-After when it is spent."""
    granted, retry_after = _grant(limit_string, scope, user_id, 1)
    if not granted:
        raise _refusal(retry_after)


def _wait(limit_string: str, scope: str, user_id: UUID | str) -> int:
    """
    0 when one unit of the user's budget `scope` would be granted now, else the seconds until
    one would be (as _grant's retry_after). Counts nothing: it only reads the windows. As
    _grant does, 0 while the limiter is switched off, and 60 when a counter cannot be read.
    """
    if not limiter.enabled:
        return 0
    key = f"user:{user_id}"
    try:
        if scope in _AI_SCOPES and not account_ai_spend_left(user_id):
            return seconds_left_today()
        strategy = _budget_counter()
        now = time.time()
        waits = [
            stats.reset_time - now
            for stats in (strategy.get_window_stats(window, key, scope) for window in parse_limits(limit_string))
            if stats.remaining < 1
        ]
    except Exception as exc:
        logger.warning("AI budget could not be checked (%s): nothing is granted", type(exc).__name__)
        return 60
    return max(1, math.ceil(max(waits))) if waits else 0


def charge_ai_pipeline(user_id: UUID | str) -> None:
    """Count one multi-agent run for the user: 429 when AI_PIPELINE_RATE_LIMIT is spent."""
    _charge(AI_PIPELINE_RATE_LIMIT, _AI_PIPELINE_SCOPE, user_id)


def ai_pipeline_allowed(user_id: UUID | str) -> bool:
    """
    charge_ai_pipeline for a WebSocket handler, which cannot answer 429: counts one
    multi-agent run for the user and says whether it is within AI_PIPELINE_RATE_LIMIT.
    """
    return _grant(AI_PIPELINE_RATE_LIMIT, _AI_PIPELINE_SCOPE, user_id, 1)[0] == 1


def _set_payer(user_id: UUID | str) -> None:
    """A second paid call of this request, should one follow, counts for the same user (BUG-710)."""
    from core.ai_payer import set_ai_payer

    set_ai_payer(lambda: grant_ai_calls(user_id) == 1)


def charge_ai_call(user_id: UUID | str) -> None:
    """Count one single model call for the user: 429 when AI_CALL_RATE_LIMIT is spent."""
    _charge(AI_CALL_RATE_LIMIT, _AI_CALL_SCOPE, user_id)
    _set_payer(user_id)


def charge_competitor_search(user_id: UUID | str) -> None:
    """Count one search for competitors' offers for the user: 429 when COMPETITOR_SEARCH_RATE_LIMIT is spent."""
    _charge(COMPETITOR_SEARCH_RATE_LIMIT, _COMPETITOR_SEARCH_SCOPE, user_id)


def check_ai_call_budget(user_id: UUID | str) -> None:
    """
    429 with Retry-After when the user's AI_CALL_RATE_LIMIT has no call left now. Counts
    nothing. For a route that reads data before it knows whether it will ask the model (the
    trend analyses): a spent budget is refused before the reads, and the call is counted, with
    charge_ai_call, right before the model is asked. Two requests can both pass the check for
    the last call: the one counted second is refused by its charge_ai_call.
    """
    retry_after = _wait(AI_CALL_RATE_LIMIT, _AI_CALL_SCOPE, user_id)
    if retry_after:
        raise _refusal(retry_after)


def grant_ai_calls(user_id: UUID | str, wanted: int = 1) -> int:
    """
    How many of `wanted` single model calls the user may make now: 0 to `wanted`, already
    counted against AI_CALL_RATE_LIMIT. For a route that has an answer without the model (a
    rule-based summary, VADER) for the calls that are not granted. None once the day's total is
    spent, whoever spent it: no provider would be asked.
    """
    if not ai_spend_left():
        return 0
    _set_payer(user_id)
    return _grant(AI_CALL_RATE_LIMIT, _AI_CALL_SCOPE, user_id, wanted)[0]
