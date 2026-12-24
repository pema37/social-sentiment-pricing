# backend/core/token_revocation.py

"""
Refresh tokens revoked on the server: Sign Out ends the session for refreshing, and a password
reset or change ends the account's other sessions.

NEW (2026-12-11, follow-up of BUG-385). POST /auth/logout only deleted the session cookies,
and POST /auth/refresh renewed every refresh token that was signed and unexpired. A copy of
a refresh token (taken from a browser, a log, a backup) therefore outlived Sign Out, and as
each refresh gave a new 7-day token, the copy could be renewed indefinitely.

Sessions ("families"). Every refresh token the auth routes mint names its session in the
claim `fid` (FAMILY_CLAIM): a sign-in starts one (new_family_id), and a refresh hands the
family of the token it was given on to the tokens it mints. Sign Out puts the family on a
denylist (revoke_family), and /refresh refuses every token of a family on it
(read_marks): the token signed out with, the tokens before it, and any chain made
from a copy of one of them. Other sessions (the merchant's other devices) are other
families, and are not touched.

A token minted before families existed has no `fid`. Its family is named after a SHA-256 of
the part of the token its signature binds byte for byte, the header and payload (family_of):
the signature itself has other spellings that python-jose verifies as the same token (a
padding "=", other unused bits in its last character, text after the padding, characters
outside base64). /refresh hands that name on, so signing out with the old token, or with any
token refreshed from it, revokes all of them, however each is spelled. /refresh hands the old
token's expiry on too (is_legacy_family): such a session ends when the token it started from
would have, at most 7 days after the deploy, whoever holds a copy. Two old tokens are two
families, though: a copy of an old token that was refreshed before this change is not linked
to the token that refresh gave, and a Sign Out with one does not end the other; the copy ends
at its own expiry.

FIX (2026-12-11, review of this change): an old token's family was named after the whole
text of the token, so a re-spelled copy escaped a Sign Out and started a family of its own,
and every refresh gave such a session 7 days more: a copy that no Sign Out reached could be
renewed indefinitely.

A family stays on the denylist for FAMILY_REVOCATION_SECONDS from the sign-out: every token
of it was minted before the sign-out and lives at most REFRESH_TOKEN_EXPIRE_DAYS, and the
leeway covers a refresh under way at the time and clocks that differ between servers.

Passwords (2026-12-23, BUG-590). A password reset or change ended no session: whoever had taken
one over kept it. Both now record when it happened, per account (end_sessions), and /refresh
refuses every refresh token issued before that time, by its claim iat, and every one without an
iat (issued_before). The record lasts as long as a family's: a refresh token older than it has
expired by then. Both times have fractions of a second: a token issued earlier in the second of
the record is refused too.

Both are kept in Redis (settings.REDIS_URL), so every worker sees them. When Redis cannot be
asked within STORE_CALL_TIMEOUT_SECONDS, or fails in any way, read_marks, revoke_family and
end_sessions raise RevocationStoreError: /refresh then renews nothing and a password is not
changed (fail closed), and /logout signs the browser out all the same (best effort).

Not covered: access tokens are checked by signature and expiry only, so a copy of one stays
valid until it expires (ACCESS_TOKEN_EXPIRE_MINUTES, 60), and a WebSocket, authenticated once
at its handshake, stays open. A session inside the Shopify admin has no refresh token: the shop's
staff get new access tokens from their Shopify session (api/v1/routes/auth_shopify.py).

No token is stored or logged here: a key holds a family id, which is either random or a hash, or
an account's id.
"""

import asyncio
import hashlib
import secrets
import time
from collections.abc import Mapping
from typing import Any, NamedTuple

import redis.asyncio as aioredis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from core.config import settings
from core.security import REFRESH_TOKEN_EXPIRE_DAYS

# The claim that names a token's family (its session).
FAMILY_CLAIM = "fid"

# For a refresh under way when its family is revoked, and for server clocks that differ.
REVOCATION_LEEWAY_SECONDS = 60

# How long a revoked family stays on the denylist: a refresh token's whole lifetime, counted
# from the sign-out (not from the token presented: the family may hold newer tokens), and the leeway.
FAMILY_REVOCATION_SECONDS = REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60 + REVOCATION_LEEWAY_SECONDS

# How long Redis may take to accept a connection, then to answer one command.
STORE_TIMEOUT_SECONDS = 1.0
# How long one question to the denylist may take in all (a connection, a command, one retry).
STORE_CALL_TIMEOUT_SECONDS = 2.0

_KEY_PREFIX = "auth:revoked:family:"
_VALID_AFTER_PREFIX = "auth:valid_after:"
# The family of a token without a fid: this prefix and the SHA-256 of its header and payload, in hex.
_LEGACY_PREFIX = "legacy-"
# The longest fid claim taken as it is (new_family_id makes 22 characters; a legacy name is 71).
_MAX_FAMILY_ID_LENGTH = 128


class RevocationStoreError(Exception):
    """
    The denylist could not be read or written: Redis is down, too slow or refused. The text is
    the class of the failure only (the failure's own text may name the Redis host).
    """


class SessionMarks(NamedTuple):
    """What the store holds against a refresh token (read_marks)."""

    # Its session was signed out.
    signed_out: bool
    # When the account's password was last reset or changed (seconds since the epoch), if it was.
    valid_after: float | None


def new_family_id() -> str:
    """The family id of a new session: 128 random bits, as URL-safe text."""
    return secrets.token_urlsafe(16)


def family_of(claims: Mapping[str, Any], raw_token: str) -> str:
    """
    The family of a refresh token whose signature has been checked: its `fid` claim, or for a
    token without a usable one (minted before families existed), a name derived from a SHA-256
    of the token's signed part, its header and payload (the text before the last "."), which the
    signature binds byte for byte. Not of the whole text: the signature has other spellings
    that python-jose verifies as the same token. The token itself is never part of the name.
    """
    family = claims.get(FAMILY_CLAIM)
    if isinstance(family, str) and 0 < len(family) <= _MAX_FAMILY_ID_LENGTH:
        return family
    signed_part = raw_token.rsplit(".", 1)[0]
    return _LEGACY_PREFIX + hashlib.sha256(signed_part.encode()).hexdigest()


def is_legacy_family(family_id: str) -> bool:
    """
    Whether the family was started by a token minted before families existed (family_of names
    it). /refresh does not renew such a session past the expiry of the token it started from.
    """
    return family_id.startswith(_LEGACY_PREFIX)


def issued_before(claims: Mapping[str, Any], valid_after: float | None) -> bool:
    """
    Whether a refresh token was issued before `valid_after`, the time its account's password was
    last reset or changed. One without a usable iat counts as issued before; with no such time
    (None), none was.
    """
    if valid_after is None:
        return False
    issued_at = claims.get("iat")
    if isinstance(issued_at, bool) or not isinstance(issued_at, int | float):
        return True
    return issued_at < valid_after


# The Redis client, made on first use, and the event loop it was made on: a connection belongs
# to the loop that opened it, so a call on another loop makes a client of its own (as
# core/ws_bridge.py does). The API process runs one loop: one client.
_client: aioredis.Redis | None = None
_client_loop: asyncio.AbstractEventLoop | None = None


def _get_client() -> aioredis.Redis:
    global _client, _client_loop
    loop = asyncio.get_running_loop()
    if _client is None or _client_loop is not loop:
        _client = aioredis.from_url(
            settings.REDIS_URL,
            socket_connect_timeout=STORE_TIMEOUT_SECONDS,
            socket_timeout=STORE_TIMEOUT_SECONDS,
            # One immediate retry (a pooled connection that Redis has closed), not redis-py's
            # default of three with backoff, which would hold a sign-in for seconds.
            retry=Retry(NoBackoff(), 1),
        )
        _client_loop = loop
    return _client


def _key(family_id: str) -> str:
    return _KEY_PREFIX + family_id


async def read_marks(family_id: str, user_id: str) -> SessionMarks:
    """
    Whether the family is on the denylist, and when the sessions of the account were last ended,
    in one command. Raises RevocationStoreError when Redis cannot say.
    """
    try:
        async with asyncio.timeout(STORE_CALL_TIMEOUT_SECONDS):
            revoked, valid_after = await _get_client().mget(_key(family_id), _VALID_AFTER_PREFIX + user_id)
        return SessionMarks(revoked is not None, None if valid_after is None else float(valid_after))
    except Exception as exc:
        raise RevocationStoreError(type(exc).__name__) from exc


async def revoke_family(family_id: str) -> None:
    """
    Put the family on the denylist for FAMILY_REVOCATION_SECONDS (again: a later sign-out
    starts the time anew). Raises RevocationStoreError when Redis cannot be written.
    """
    try:
        async with asyncio.timeout(STORE_CALL_TIMEOUT_SECONDS):
            await _get_client().set(_key(family_id), "1", ex=FAMILY_REVOCATION_SECONDS)
    except Exception as exc:
        raise RevocationStoreError(type(exc).__name__) from exc


async def end_sessions(user_id: str) -> None:
    """
    End the sessions the account has now: record the time, for FAMILY_REVOCATION_SECONDS, before
    which no refresh token of it is accepted. Raises RevocationStoreError when Redis cannot be
    written.
    """
    try:
        async with asyncio.timeout(STORE_CALL_TIMEOUT_SECONDS):
            await _get_client().set(_VALID_AFTER_PREFIX + user_id, time.time(), ex=FAMILY_REVOCATION_SECONDS)
    except Exception as exc:
        raise RevocationStoreError(type(exc).__name__) from exc
