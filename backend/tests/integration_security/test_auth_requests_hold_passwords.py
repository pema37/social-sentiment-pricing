"""
What the auth routes do with a password the hasher takes none of, and with a request they cannot
read (both fixed 2026-12-23).

core.security.hash_password and verify_password raise a ValueError for a password with a NUL, of
more than 4096 characters or with no UTF-8 form. POST /auth/login and /auth/login/oauth answered
500 to one, and only for an address that has an account, which told the caller who has one. Now it
is a wrong password there. POST /auth/register and /auth/reset-password answered 500 too; they
refuse it with a fixed text.

FastAPI's 422 repeats the input it refused, so a password or a token came back in the answer. The
auth routes have the route class of the users routes now (core.routing.NoInputInErrorsRoute).

The auth routes are those of test_r3_mail_c_refresh_revocation.py, imported from there, so the
tests' parameters of the same names are no redefinition.
"""

# ruff: noqa: F811

import importlib
import json
import logging
import time
from urllib.parse import quote_plus

import pytest
from sqlmodel import select

from core.common_passwords import COMMON_PASSWORD
from tests.integration_security.test_r3_mail_c_refresh_revocation import (  # noqa: F401  fixtures and helpers
    FORM_LOGIN,
    LOGIN,
    PASSWORD,
    REFRESH,
    auth_routes,
    logged,
    password_hash,
    people,
    revocation,
    set_cookies,
    site,
    store,
)

REGISTER = "/api/v1/auth/register"
RESET = "/api/v1/auth/reset-password"
FORGOT = "/api/v1/auth/forgot-password"

WRONG_PASSWORD = {"detail": "Incorrect email or password"}
NEWCOMER = "new.merchant@example.com"

# The hasher raises for each, by the exception named; json.dumps spells the last one "\ud800".
UNHASHABLE = [
    pytest.param(f"{PASSWORD}\x00", "PasswordValueError", id="nul"),
    pytest.param("x" * 4097, "PasswordSizeError", id="too-long"),
    pytest.param(f"{PASSWORD}\ud800", "UnicodeEncodeError", id="no-utf-8-form"),
]
NUL = f"{PASSWORD}\x00"  # of a length the schemas take


async def post(client, path, body):
    return await client.post(path, content=json.dumps(body), headers={"Content-Type": "application/json"})


def warnings_and_worse(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]


# ---------------------------------------------------------------------------
# A password the hasher raises for
# ---------------------------------------------------------------------------


class TestAPasswordTheHasherRaisesFor:
    @pytest.mark.parametrize(("password", "error"), UNHASHABLE)
    async def test_is_a_wrong_password_at_sign_in(self, site, people, caplog, password, error):
        """The answer does not tell whether the address has an account."""
        caplog.set_level(logging.WARNING)

        account = await post(site.browser(), LOGIN, {"email": people.merchant.email, "password": password})
        warned = warnings_and_worse(caplog)
        nobody = await post(site.browser(), LOGIN, {"email": "nobody@example.com", "password": password})

        assert (account.status_code, account.json()) == (nobody.status_code, nobody.json()) == (401, WRONG_PASSWORD)
        assert set_cookies(account) == {}
        assert len(warned) == 1 and error in warned[0] and str(people.merchant.id) in warned[0]
        assert PASSWORD not in logged(caplog) and people.merchant.email not in logged(caplog)

    @pytest.mark.parametrize(("password", "error"), UNHASHABLE[:2])
    async def test_is_a_wrong_password_in_the_form(self, site, people, password, error):
        form = f"username={quote_plus(people.merchant.email)}&password={quote_plus(password)}"

        response = await site.browser(None).post(
            FORM_LOGIN, content=form, headers={"Content-Type": "application/x-www-form-urlencoded"}
        )

        assert (response.status_code, response.json()) == (401, WRONG_PASSWORD)

    async def test_a_nul_in_the_forms_address_is_no_account(self, site, people, sqlite):
        """PostgreSQL's driver raises for one (a 500). SQLite does not: the database is not to be asked."""
        sqlite.statements.clear()

        response = await site.browser(None).post(FORM_LOGIN, data={"username": "a\x00@example.com", "password": "x"})

        assert (response.status_code, response.json()) == (401, WRONG_PASSWORD)
        assert sqlite.statements == []

    async def test_an_account_whose_hash_cannot_be_read(self, site, people, db, tables, caplog):
        """Not a 500 either; the log says that the hash is the problem."""
        user = (await db.execute(select(tables.User).where(tables.User.id == people.merchant.id))).scalar_one()
        user.hashed_password = "not-a-hash"
        await db.commit()

        response = await post(site.browser(), LOGIN, {"email": people.merchant.email, "password": PASSWORD})

        assert (response.status_code, response.json()) == (401, WRONG_PASSWORD)
        assert "UnknownHashError" in logged(caplog)

    async def test_opens_no_account(self, site, db, tables, caplog):
        response = await post(site.browser(), REGISTER, {"email": NEWCOMER, "password": NUL})

        assert response.status_code == 400, response.text
        assert response.json() == {"detail": "Password has characters that cannot be used"}
        assert (await db.execute(select(tables.User).where(tables.User.email == NEWCOMER))).first() is None
        assert PASSWORD not in logged(caplog)

    @pytest.mark.parametrize("unusable", [NUL, "password123"], ids=["nul", "common"])
    async def test_resets_nothing_and_leaves_the_link_usable(self, site, people, store, caplog, unusable):
        """A 422, as for a password of another length: the reset page takes a 400 for a dead link."""
        security = importlib.import_module("core.security")
        now = int(time.time())
        token = security.jwt.encode(
            {"sub": str(people.merchant.id), "type": "reset", "iat": now + 1, "exp": now + 1800},
            security.SECRET_KEY,
            algorithm=security.ALGORITHM,
        )

        refused = await post(site.browser(), RESET, {"token": token, "new_password": unusable})
        written = list(store.calls)
        accepted = await post(site.browser(), RESET, {"token": token, "new_password": "Another-Horse-8"})

        assert refused.status_code == 422, refused.text
        if unusable == NUL:
            assert refused.json() == {"detail": "New password has characters that cannot be used"}
        else:  # BUG-731: the reset page knows it by its type
            assert [error["type"] for error in refused.json()["detail"]] == ["common_password"]
        assert written == []  # no session was ended
        assert accepted.status_code == 200, accepted.text
        assert unusable not in refused.text and unusable not in logged(caplog)
        assert PASSWORD not in logged(caplog) and token not in logged(caplog)

    @pytest.mark.parametrize(
        ("path", "body", "field"),
        [
            pytest.param(REGISTER, {"email": NEWCOMER, "password": f"{PASSWORD}\ud800"}, "password", id="register"),
            pytest.param(RESET, {"token": "x", "new_password": f"{PASSWORD}\ud800"}, "new_password", id="reset"),
        ],
    )
    async def test_with_no_utf_8_form_is_refused_by_the_schema(self, site, path, body, field):
        """A text with a rule of length must have one. FastAPI's answer repeated it, and was a 500."""
        response = await post(site.browser(), path, body)

        assert response.status_code == 422, response.text
        assert [(error["type"], error["loc"]) for error in response.json()["detail"]] == [
            ("string_unicode", ["body", field])
        ]
        assert PASSWORD not in response.text


class TestThePasswordOfANewAccount:
    @pytest.mark.parametrize(("length", "status"), [(1, 422), (7, 422), (8, 201), (128, 201), (129, 422), (5000, 422)])
    async def test_has_8_to_128_characters(self, site, length, status):
        password = ("four seldom kettles whistle, " * 200)[:length]  # one that nobody else has

        response = await post(site.browser(), REGISTER, {"email": NEWCOMER, "password": password})

        assert response.status_code == status, response.text

    @pytest.mark.parametrize("password", ["password123", "Password1!", "P@ssw0rd2026", "12345678"])
    async def test_is_none_that_too_many_people_use(self, site, db, tables, caplog, password):
        """BUG-731. The sign-up page shows the text of the error as it is."""
        caplog.set_level(logging.DEBUG)

        response = await post(site.browser(), REGISTER, {"email": NEWCOMER, "password": password})

        assert response.status_code == 422, response.text
        assert [(error["type"], error["loc"], error["msg"]) for error in response.json()["detail"]] == [
            ("common_password", ["body", "password"], COMMON_PASSWORD)
        ]
        assert password not in response.text and password not in logged(caplog)
        assert (await db.execute(select(tables.User).where(tables.User.email == NEWCOMER))).first() is None

    async def test_a_common_one_does_not_tell_whether_the_address_has_an_account(self, site, people):
        answers = [
            await post(site.browser(), REGISTER, {"email": email, "password": "password123"})
            for email in (people.merchant.email, NEWCOMER)
        ]

        assert answers[0].status_code == 422
        assert answers[0].text == answers[1].text

    async def test_an_older_account_signs_in_with_a_common_one(self, site, people, db, tables):
        """The rule is for new passwords: nobody is locked out by it."""
        security = importlib.import_module("core.security")
        user = (await db.execute(select(tables.User).where(tables.User.id == people.merchant.id))).scalar_one()
        user.hashed_password = security.hash_password("password123")
        await db.commit()

        response = await post(site.browser(), LOGIN, {"email": people.merchant.email, "password": "password123"})

        assert response.status_code == 200, response.text

    async def test_a_sign_in_has_no_rule_of_length(self, site, people):
        """An older account may have a password of another length."""
        for password in ("", "x", "x" * 200):
            response = await post(site.browser(), LOGIN, {"email": people.merchant.email, "password": password})
            assert response.status_code == 401, response.text


class TestTheNameOfANewAccount:
    @pytest.mark.parametrize(
        ("name", "error"),
        [
            pytest.param("Pat \ud800", "string_unicode", id="no-utf-8-form"),
            pytest.param("Pat \x00", "string_pattern_mismatch", id="nul"),
            pytest.param("x" * 256, "string_too_long", id="longer-than-its-column"),
        ],
    )
    async def test_one_the_database_cannot_hold_is_refused(self, site, name, error):
        """The bug: 500, from the database's driver."""
        response = await post(site.browser(), REGISTER, {"email": NEWCOMER, "password": PASSWORD, "full_name": name})

        assert response.status_code == 422, response.text
        assert [(each["type"], each["loc"]) for each in response.json()["detail"]] == [(error, ["body", "full_name"])]

    @pytest.mark.parametrize("name", [None, "", "Zoë Müller 😀", "two\nlines", "x" * 255])
    async def test_every_other_one_is_kept(self, site, name):
        response = await post(site.browser(), REGISTER, {"email": NEWCOMER, "password": PASSWORD, "full_name": name})

        assert (response.status_code, response.json().get("full_name")) == (201, name), response.text


# ---------------------------------------------------------------------------
# The answer to a request that cannot be read
# ---------------------------------------------------------------------------

SECRET = "s3cret-typed"

MALFORMED = [
    pytest.param(REGISTER, {"password": SECRET}, ["body", "email"], id="register-no-email"),
    pytest.param(REGISTER, {"email": NEWCOMER, "password": "s3cret"}, ["body", "password"], id="register-short"),
    pytest.param(REGISTER, {"email": NEWCOMER, "password": SECRET * 20}, ["body", "password"], id="register-long"),
    pytest.param(LOGIN, {"password": SECRET}, ["body", "email"], id="login-no-email"),
    pytest.param(LOGIN, {"email": NEWCOMER, "password": [SECRET]}, ["body", "password"], id="login-list"),
    pytest.param(LOGIN, [SECRET], ["body"], id="login-not-an-object"),
    pytest.param(REFRESH, {"refresh_token": [SECRET]}, ["body", "refresh_token"], id="refresh-list"),
    pytest.param(REFRESH, {"token": SECRET}, ["body", "refresh_token"], id="refresh-other-name"),
    pytest.param(RESET, {"token": SECRET}, ["body", "new_password"], id="reset-no-password"),
    pytest.param(RESET, {"token": SECRET, "new_password": "s3cret"}, ["body", "new_password"], id="reset-short"),
    pytest.param(RESET, {"new_password": SECRET}, ["body", "token"], id="reset-no-token"),
    pytest.param(FORGOT, {"mail": SECRET}, ["body", "email"], id="forgot-other-name"),
]


class TestAMalformedRequest:
    @pytest.mark.parametrize(("path", "body", "field"), MALFORMED)
    async def test_the_answer_names_the_field_and_not_the_input(self, site, path, body, field):
        """`loc` and `msg` stay: the frontend reads them (lib/api/client.ts, parseFieldErrors)."""
        response = await post(site.browser(), path, body)

        assert response.status_code == 422, response.text
        assert "s3cret" not in response.text
        [error] = response.json()["detail"]
        assert error["loc"] == field
        assert error["msg"] and error["type"] and "input" not in error

    async def test_the_form_too(self, site):
        response = await site.browser(None).post(FORM_LOGIN, data={"password": SECRET})

        assert response.status_code == 422, response.text
        assert "s3cret" not in response.text
        assert response.json()["detail"][0]["loc"] == ["body", "username"]

    async def test_text_that_is_not_json(self, site):
        response = await site.browser().post(
            LOGIN, content=f'{{"password": "{SECRET}"', headers={"Content-Type": "application/json"}
        )

        assert response.status_code == 422, response.text
        assert "s3cret" not in response.text

    async def test_the_rate_limit_still_counts(self, site):
        browser = site.browser()

        answers = [await post(browser, LOGIN, {"email": NEWCOMER, "password": SECRET}) for _ in range(6)]

        assert [answer.status_code for answer in answers] == [401] * 5 + [429]
