"""
An access token python-jose cannot parse is an invalid token (BUG-937, fixed 2026-12-23).

BUG-593 fixed this for the refresh tokens (test_r3b_authfix_refresh_tokens.py, which tells how
python-jose comes to raise RecursionError for a header of JSON nested too deep).
core.security.decode_access_token catches python-jose's JWTError only, and its two callers did
not guard the call: with such a token, as the bearer or in the session cookie, every signed-in
route answered 500, before any rate limit of its own counted the request, and a WebSocket
handshake failed. In production main.py's handler reports each such 500 to Sentry and sends an
alert. Now core.deps.access_token_claims takes it for an invalid token: 401, and 1008 for a
WebSocket.

The auth routes and the WebSocket routes are those of test_r3_mail_c_refresh_revocation.py and
test_websocket_origin.py, imported from there, so the tests' parameters of the same names are no
redefinition.
"""

# ruff: noqa: F811

import importlib
import logging
from uuid import uuid4

import pytest
from starlette.websockets import WebSocketDisconnect

from tests.integration_security.test_r3_mail_c_refresh_revocation import (  # noqa: F401  fixtures and helpers
    COOKIE_DOMAIN,
    ME,
    auth_routes,
    logged,
    password_hash,
    people,
    revocation,
    site,
    store,
)
from tests.integration_security.test_r3b_authfix_refresh_tokens import (
    NESTED,
    _Halt,
    no_error_logged,
    no_part_of_the_token_logged,
)
from tests.integration_security.test_websocket_origin import (  # noqa: F401  fixtures and helpers
    FRONTEND,
    SOCKETS,
    client,
    handshake,
    manager,
    registered,
    session_of,
    socket_routes,
)

UNAUTHENTICATED = (401, {"detail": "Could not validate credentials"}, "Bearer")
INVALID_TOKEN = (1008, "Invalid or expired token")


def answer(response) -> tuple[int, dict, str | None]:
    return response.status_code, response.json(), response.headers.get("www-authenticate")


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def with_cookie(site, token: str):
    """A browser whose session cookie is `token`."""
    browser = site.browser()
    browser.cookies.set("ssp_access_token", token, domain=COOKIE_DOMAIN)
    return browser


def warnings(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]


def test_python_jose_raises_recursion_error_on_it(real_application_modules):
    """The cause, below the callers: core.security (unchanged) lets RecursionError through."""
    with pytest.raises(RecursionError):
        importlib.import_module("core.security").decode_access_token(NESTED)


class TestASignedInRoute:
    @pytest.mark.parametrize("presented_in", ["bearer", "cookie"])
    async def test_answers_its_401(self, site, caplog, presented_in):
        """The bug: 500. One warning, which names the exception's class and nothing of the token."""
        caplog.set_level(logging.DEBUG)

        if presented_in == "bearer":
            response = await site.browser().get(ME, headers=bearer(NESTED))
        else:
            response = await with_cookie(site, NESTED).get(ME)

        assert answer(response) == UNAUTHENTICATED
        assert len(warnings(caplog)) == 1 and "RecursionError" in warnings(caplog)[0]
        assert no_part_of_the_token_logged(caplog)
        assert no_error_logged(caplog)

    async def test_the_bearer_still_wins_over_the_cookie(self, site, people):
        """Such a bearer is not rescued by a good cookie, and such a cookie is not read beside a good bearer."""
        good = session_of(str(people.merchant.id))

        bad_bearer = await with_cookie(site, good).get(ME, headers=bearer(NESTED))
        bad_cookie = await with_cookie(site, NESTED).get(ME, headers=bearer(good))

        assert answer(bad_bearer) == UNAUTHENTICATED
        assert (bad_cookie.status_code, bad_cookie.json()["email"]) == (200, people.merchant.email)


class TestAWebSocketHandshake:
    @pytest.mark.parametrize("presented_in", ["query", "cookie"])
    @pytest.mark.parametrize("path", SOCKETS)
    def test_is_closed_with_1008(self, client, caplog, path, presented_in):
        """The bug: the exception left the route, and the server failed the handshake."""
        caplog.set_level(logging.DEBUG)
        query, cookie = (f"?token={NESTED}", None) if presented_in == "query" else ("", NESTED)

        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(f"{path}{query}", headers=handshake(cookie, [FRONTEND])):
                pass

        assert (refused.value.code, refused.value.reason) == INVALID_TOKEN
        assert len(warnings(caplog)) == 1 and "RecursionError" in warnings(caplog)[0]
        assert no_error_logged(caplog)

    def test_in_the_query_it_is_not_rescued_by_a_good_cookie(self, client, manager):
        merchant = str(uuid4())

        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(
                f"/api/v1/ws/prices?token={NESTED}", headers=handshake(session_of(merchant), [FRONTEND])
            ):
                pass

        assert (refused.value.code, refused.value.reason) == INVALID_TOKEN
        assert registered(manager, merchant) == 0


class TestWhateverTheDecoderRaises:
    @pytest.fixture
    def decoder_raises(self, real_application_modules, monkeypatch):
        """core.deps with a decoder that raises `error`."""
        deps = importlib.import_module("core.deps")

        def raising(error):
            def decode_access_token(token):
                raise error

            monkeypatch.setattr(deps, "decode_access_token", decode_access_token)
            return deps

        return raising

    @pytest.mark.parametrize(
        "error",
        [
            RecursionError("maximum recursion depth exceeded"),
            UnicodeEncodeError("utf-8", "the-token", 0, 1, "surrogates not allowed"),
            KeyError("the-token"),
        ],
        ids=lambda error: type(error).__name__,
    )
    def test_an_exception_is_an_invalid_token(self, decoder_raises, caplog, error):
        """The warning names the class only: an exception's text can quote the token."""
        caplog.set_level(logging.DEBUG)

        assert decoder_raises(error).access_token_claims("the-token") is None
        assert len(warnings(caplog)) == 1 and type(error).__name__ in warnings(caplog)[0]
        assert "the-token" not in logged(caplog) and all(record.exc_info is None for record in caplog.records)

    def test_what_is_no_exception_goes_through(self, decoder_raises):
        """Exception, not BaseException: a cancellation or an interrupt is not taken for a bad token."""
        with pytest.raises(_Halt):
            decoder_raises(_Halt()).access_token_claims("the-token")
