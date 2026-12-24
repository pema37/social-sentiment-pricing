"""
POST /auth/reset-password and a reset token python-jose cannot parse (found in the re-check of the
refresh tokens' fix, fixed 2026-12-21).

The route decoded the token with core.security.decode_reset_token, which catches only python-jose's
JWTError. python-jose raises other errors before it checks the signature: it encodes the token as
UTF-8 outside its own error handling (UnicodeEncodeError for text with no UTF-8 form, a lone
surrogate, which JSON can spell), and it json-loads the header catching only ValueError
(RecursionError for a header of JSON nested too deep). Either made the route answer 500 instead of
its 400; main.py's handler logs every such 500 at ERROR with its traceback, reports it to Sentry
and, in production, sends an alert (Slack and e-mail) for each request.

The rule of the refresh tokens (test_r3b_authfix_refresh_tokens.py) holds here too: text
python-jose cannot parse is no token. The route refuses it with its 400.

The auth routes are those of test_r3_mail_c_refresh_revocation.py (the router alone, on FastAPI's
own error handlers), imported from there, so the tests' parameters of the same names are no
redefinition.
"""

# ruff: noqa: F811

import importlib
import json
import logging

import pytest

from tests.integration_security.test_r3_mail_c_refresh_revocation import (  # noqa: F401  fixtures and helpers
    auth_routes,
    logged,
    password_hash,
    people,
    revocation,
    site,
    store,
)
from tests.integration_security.test_r3b_authfix_refresh_tokens import NESTED

RESET = "/api/v1/auth/reset-password"
NEW_PASSWORD = "Correct-Horse-8"
# The route's refusal, in the body FastAPI's own handler gives an HTTPException (no main.py here).
RESET_REFUSED = {"detail": "Invalid or expired reset token"}

# A lone surrogate: text with no UTF-8 form. JSON spells it "\ud800", and the schema accepts it.
NOT_UNICODE = "\ud800"

UNPARSABLE = [
    pytest.param(NESTED, RecursionError, id="header-nested-too-deep"),
    pytest.param(NOT_UNICODE, UnicodeEncodeError, id="no-utf-8-form"),
]


def reset_body(token: str) -> bytes:
    """POST /reset-password's body; json.dumps writes a lone surrogate as the escape "\\ud800"."""
    return json.dumps({"token": token, "new_password": NEW_PASSWORD}).encode()


def nothing_of_the_tokens_logged(caplog) -> bool:
    """Neither token in the logs: not NESTED's text nor the header it decodes to, not the surrogate."""
    text = logged(caplog)
    return NESTED[:64] not in text and "e30.c2ln" not in text and "[[[[" not in text and NOT_UNICODE not in text


class TestResetTokensPythonJoseCannotParse:
    @pytest.mark.parametrize(("text", "error"), UNPARSABLE)
    def test_python_jose_raises_on_them(self, real_application_modules, text, error):
        """The cause, below the route: core.security (unchanged) lets both through."""
        security = importlib.import_module("core.security")

        with pytest.raises(error):
            security.decode_reset_token(text)

    def test_they_are_no_token(self, auth_routes):
        assert auth_routes._reset_token_subject(NESTED) is None
        assert auth_routes._reset_token_subject(NOT_UNICODE) is None
        assert auth_routes._reset_token_subject("not-a-token") is None

    def test_a_reset_token_still_names_its_account(self, auth_routes, real_application_modules):
        token = importlib.import_module("core.security").create_reset_token("an-account-id")

        assert auth_routes._reset_token_subject(token) == "an-account-id"

    @pytest.mark.parametrize(("text", "error"), UNPARSABLE)
    async def test_reset_password_refuses_them(self, site, auth_routes, caplog, text, error):
        """The route's 400, no error logged, and a warning that names the class, nothing of the token."""
        caplog.set_level(logging.DEBUG)

        response = await site.browser(None).post(
            RESET, content=reset_body(text), headers={"Content-Type": "application/json"}
        )

        assert response.status_code == 400, (response.status_code, response.text[:200])
        assert response.json() == RESET_REFUSED
        warnings = [
            record
            for record in caplog.records
            if record.name == auth_routes.__name__ and record.levelno == logging.WARNING
        ]
        assert [error.__name__ in record.getMessage() for record in warnings] == [True], logged(caplog)
        assert nothing_of_the_tokens_logged(caplog)
        assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []
