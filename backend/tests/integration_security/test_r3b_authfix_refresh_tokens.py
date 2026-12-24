"""
Two edges of the refresh tokens POST /auth/refresh and POST /auth/logout read (the follow-up of
BUG-592 and BUG-593, fixed 2026-12-21).

Text python-jose cannot parse is no token. python-jose json-loads a token's header before it
checks the signature, and catches only ValueError there: a header that decodes to JSON nested
too deep raised RecursionError (on Python 3.11 fewer than its recursion limit of 1,000 levels,
1.3 KB of base64; on 3.13 about 10,000). `_refresh_claims` caught only UnicodeEncodeError (text
with no UTF-8 form), so such a token, in the body or the cookie, made /refresh answer 500, and
/logout answer 500 having deleted no cookie and revoked nothing. main.py's handler logs every
such 500 at ERROR, reports it to Sentry and, in production, sends an alert (Slack and e-mail)
for each request.

A session started before sessions existed (a refresh token without `fid`) is not renewed past the
token it started from: /refresh gives the new refresh token the time the old one has left. At the
old token's expiry instant that time is timedelta(0), which core.security.create_refresh_token
takes for "no lifetime given" (`expires_delta or 7 days`): that refresh minted a token of 7 days.
In the last second python-jose still accepts (it compares whole seconds) the time left is below
zero, and the token minted had expired already. Such a token is refused now, with the 401 of a
dead token.

The application, the denylist in memory and the helpers are those of
test_r3_mail_c_refresh_revocation.py, imported from there, so the tests' parameters of the same
names are no redefinition.
"""

# ruff: noqa: F811

import base64
import importlib
import json
import logging
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from tests.integration_security.test_r3_mail_c_refresh_revocation import (  # noqa: F401  fixtures and helpers
    LOGOUT,
    REFRESH,
    REFUSED,
    api_error,
    auth_routes,
    claims,
    deleted_as_set,
    holding,
    logged,
    old_refresh_token,
    password_hash,
    people,
    revocation,
    signed_in,
    site,
    store,
)

# More levels than json.loads takes on any Python here: 3.11 raises RecursionError below its
# recursion limit of 1,000, 3.13 from about 10,000.
NESTED_LEVELS = 11_000


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


# A token whose header decodes to 11,000 nested JSON arrays ("{}" as payload, "sig" as signature).
NESTED = f"{b64url(b'[' * NESTED_LEVELS)}.e30.c2ln"
# The body of a request that sends it, within the 16 KiB POST /logout reads a token from.
NESTED_BODY = json.dumps({"refresh_token": NESTED}).encode()


def no_part_of_the_token_logged(caplog) -> bool:
    """Nothing of NESTED in the logs: neither its text nor the header it decodes to."""
    text = logged(caplog)
    return NESTED[:64] not in text and "e30.c2ln" not in text and "[[[[" not in text


def no_error_logged(caplog) -> bool:
    return [record for record in caplog.records if record.levelno >= logging.ERROR] == []


class _Halt(BaseException):
    """Not an Exception, like KeyboardInterrupt and asyncio.CancelledError."""


# ---------------------------------------------------------------------------
# Text python-jose cannot parse is no token
# ---------------------------------------------------------------------------


class TestTextPythonJoseCannotParse:
    def test_python_jose_raises_recursion_error_on_it(self, real_application_modules):
        """The cause, below the routes: core.security (unchanged) lets RecursionError through."""
        security = importlib.import_module("core.security")

        with pytest.raises(RecursionError):
            security.decode_refresh_token(NESTED)

    def test_it_is_no_token(self, auth_routes):
        assert auth_routes._refresh_claims(NESTED) is None
        assert auth_routes._refresh_claims("\ud800") is None
        assert auth_routes._refresh_claims("not-a-token") is None

    @pytest.mark.parametrize(
        "error",
        [
            RecursionError("maximum recursion depth exceeded"),
            ValueError("header"),
            KeyError("alg"),
            RuntimeError("jose"),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_any_exception_of_the_decoder_is_no_token(self, auth_routes, monkeypatch, caplog, error):
        """Whatever python-jose raises for a text: no token, and a warning that names the class only."""
        caplog.set_level(logging.DEBUG)

        def decode_refresh_token(token):
            raise error

        monkeypatch.setattr(auth_routes, "decode_refresh_token", decode_refresh_token)

        assert auth_routes._refresh_claims(NESTED) is None
        warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1, logged(caplog)
        assert type(error).__name__ in warnings[0].getMessage()
        assert no_part_of_the_token_logged(caplog)
        assert no_error_logged(caplog)

    def test_what_is_no_exception_goes_through(self, auth_routes, monkeypatch):
        """Exception, not BaseException: a cancellation or an interrupt is not taken for a bad token."""

        def decode_refresh_token(token):
            raise _Halt

        monkeypatch.setattr(auth_routes, "decode_refresh_token", decode_refresh_token)

        with pytest.raises(_Halt):
            auth_routes._refresh_claims(NESTED)

    async def test_sign_out_with_it_in_the_body(self, site, people, store, caplog):
        """Sign Out signs out all the same: 200, both cookies deleted, the cookie's session revoked."""
        caplog.set_level(logging.DEBUG)
        browser, login = await signed_in(site, people.merchant)
        assert len(NESTED_BODY) <= 16 * 1024

        response = await browser.post(LOGOUT, content=NESTED_BODY, headers={"Content-Type": "application/json"})

        assert response.status_code == 200, response.text
        assert response.json() == {"message": "Logged out"}
        assert deleted_as_set(response)
        assert store.revoked_families() == {claims(login["refresh_token"])["fid"]}
        assert no_part_of_the_token_logged(caplog)
        assert no_error_logged(caplog)

    @pytest.mark.parametrize("presented_in", ["body", "cookie"])
    async def test_refresh_refuses_it(self, site, store, caplog, presented_in):
        """Refused with the 401 of a dead token, the cookies deleted, and Redis not asked."""
        caplog.set_level(logging.DEBUG)

        if presented_in == "body":
            response = await site.browser(None).post(
                REFRESH, content=NESTED_BODY, headers={"Content-Type": "application/json"}
            )
        else:
            response = await holding(site, NESTED).post(REFRESH)

        assert response.status_code == 401, response.text
        assert api_error(response) == REFUSED
        assert deleted_as_set(response)
        assert store.calls == []
        assert no_part_of_the_token_logged(caplog)
        assert no_error_logged(caplog)


# ---------------------------------------------------------------------------
# A session from before sessions existed, with no time left
# ---------------------------------------------------------------------------


def at(auth_routes, monkeypatch, moment: float) -> None:
    """Set the clock of the auth routes (not python-jose's, nor core.security's) to `moment`."""
    monkeypatch.setattr(auth_routes, "time", SimpleNamespace(time=lambda: moment))


class TestOldSessionsWithNoTimeLeft:
    @pytest.mark.parametrize(
        "after_exp",
        [
            pytest.param(0.0, id="at-the-expiry-instant"),
            pytest.param(0.5, id="in-the-last-second-python-jose-accepts"),
        ],
    )
    async def test_an_old_token_with_no_time_left_is_refused(
        self, site, people, store, auth_routes, monkeypatch, after_exp
    ):
        """
        At its exp the time left is timedelta(0), and create_refresh_token minted 7 days for it;
        half a second later it is below zero, and the token minted had expired already.
        """
        old = old_refresh_token(people.merchant, expires_delta=timedelta(hours=1))
        exp = claims(old)["exp"]
        at(auth_routes, monkeypatch, exp + after_exp)

        response = await holding(site, old).post(REFRESH)

        assert response.status_code == 401, (response.status_code, response.text[:200])
        assert api_error(response) == REFUSED
        assert deleted_as_set(response)
        assert store.revoked_families() == frozenset()

    async def test_an_old_token_with_a_millisecond_left_still_renews_until_then(
        self, site, people, store, auth_routes, monkeypatch
    ):
        """Renewed for the millisecond it has left by the routes' clock: by the real one, it expires now."""
        old = old_refresh_token(people.merchant, expires_delta=timedelta(hours=1))
        exp = claims(old)["exp"]
        at(auth_routes, monkeypatch, exp - 0.001)

        response = await holding(site, old).post(REFRESH)

        assert response.status_code == 200, response.text
        assert claims(response.json()["refresh_token"])["exp"] <= time.time() + 1

    async def test_a_session_started_since_is_not_concerned(self, site, people, store, auth_routes, monkeypatch):
        """A token with a fid gets REFRESH_TOKEN_EXPIRE_DAYS at each refresh, whatever its own exp."""
        browser, login = await signed_in(site, people.merchant)
        at(auth_routes, monkeypatch, float(claims(login["refresh_token"])["exp"]))

        response = await browser.post(REFRESH)

        assert response.status_code == 200, response.text
        assert abs(claims(response.json()["refresh_token"])["exp"] - (time.time() + 7 * 24 * 60 * 60)) <= 60
