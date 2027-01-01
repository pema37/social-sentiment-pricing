"""
A password reset or change ends the account's other sessions (BUG-590).

Until 2026-12-23 neither did: whoever had taken a session over kept it after the owner set a new
password, and its refresh token renewed itself for 7 days at a time.

Now both routes record the time in Redis (core.token_revocation.end_sessions), and POST /auth/refresh
refuses a refresh token issued before it (claim iat), with the 401 of a signed-out session. The
record is written twice: before the new password is stored, so that a store that cannot be written
changes nothing (503), and again after it, because a sign-in with the old password or a refresh may
run at the same moment. POST /users/me/change-password signs its caller in anew.

Of two requests that set a new password at the same moment, only the first does: the other one was
let in by the old password, or by a reset link that has been used since.

Not ended: access tokens (valid until they expire, up to 60 minutes).

The auth and users routes on a real AsyncSession (in-memory SQLite) and FakeRedis, all from
test_r3_mail_c_refresh_revocation.py, so the tests' parameters of the same names are no
redefinition.
"""

# ruff: noqa: F811

import importlib
import logging
import time
from types import SimpleNamespace

import pytest

from tests.integration_security.test_r3_mail_c_refresh_revocation import (  # noqa: F401  fixtures and helpers
    FAMILY_KEY,
    LOGIN,
    ME,
    PASSWORD,
    REDIS_HOST,
    REFRESH,
    REFUSED,
    SESSION_COOKIES,
    UNAVAILABLE,
    WEEK_AND_A_MINUTE,
    api_error,
    claims,
    cookie_attributes,
    deleted_as_set,
    holding,
    legacy_family,
    logged,
    old_refresh_token,
    password_hash,
    people,
    revocation,
    set_cookies,
    signed_in,
    site,
    store,
)

RESET = "/api/v1/auth/reset-password"
CHANGE = "/api/v1/users/me/change-password"

NEW_PASSWORD = "Another-Horse-8"
NOT_CHANGED_TEXT = "The password could not be changed right now. Please try again."
NOT_CHANGED = (503, {"detail": NOT_CHANGED_TEXT, "error": NOT_CHANGED_TEXT, "status_code": 503})

VALID_AFTER_KEY = "auth:valid_after:"


@pytest.fixture(scope="module")
def auth_routes(real_application_modules):
    """The auth routes as main.py imports them: users.py uses the same module."""
    return importlib.import_module("api.v1.routes.auth")


@pytest.fixture(scope="module")
def users_routes(auth_routes):
    return importlib.import_module("api.v1.routes.users")


@pytest.fixture(autouse=True)
def account_routes(site, users_routes):
    site.app.include_router(users_routes.router, prefix="/api/v1")


@pytest.fixture(autouse=True)
def clock(auth_routes, users_routes, revocation, monkeypatch):
    """The clock of the routes and of the store, moved by the tests (not python-jose's)."""
    clock = SimpleNamespace(now=int(time.time()) + 0.5)
    for module in (auth_routes, users_routes, revocation):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: clock.now), raising=False)
    return clock


@pytest.fixture
def reset_token(auth_routes):
    """A reset token of `person`. Its iat is a second ahead: the account was made in this second."""

    def token(person) -> str:
        security = importlib.import_module("core.security")
        now = int(time.time())
        return security.jwt.encode(
            {"sub": str(person.id), "type": "reset", "iat": now + 1, "exp": now + 1800},
            security.SECRET_KEY,
            algorithm=security.ALGORITHM,
        )

    return token


@pytest.fixture
def new_password_by(site, people, reset_token):
    """
    new_password_by("reset" | "change") -> the answer of the route that sets the merchant's new
    password; for a change, called by a browser of its own that is signed in, or by `browser`.
    """

    async def set_it(route: str, browser=None):
        if route == "reset":
            body = {"token": reset_token(people.merchant), "new_password": NEW_PASSWORD}
            return await site.browser().post(RESET, json=body)
        if browser is None:
            browser, _ = await signed_in(site, people.merchant)
        return await browser.post(CHANGE, json={"current_password": PASSWORD, "new_password": NEW_PASSWORD})

    return set_it


async def signs_in(site, person, password) -> bool:
    response = await site.browser().post(LOGIN, json={"email": person.email, "password": password})
    assert response.status_code in (200, 401), response.text
    return response.status_code == 200


def marks(store) -> dict[str, float]:
    """account id -> the time its sessions were ended."""
    return {
        name.removeprefix(VALID_AFTER_KEY): float(value)
        for name, (value, _) in store.entries.items()
        if name.startswith(VALID_AFTER_KEY)
    }


BOTH = pytest.mark.parametrize("route", ["reset", "change"])


# ---------------------------------------------------------------------------
# The sessions opened before
# ---------------------------------------------------------------------------


class TestTheOtherSessionsEnd:
    @BOTH
    async def test_a_session_opened_before_cannot_refresh(self, site, people, clock, new_password_by, route):
        """The bug: whoever held a session before the new password kept it."""
        thief, _ = await signed_in(site, people.merchant)
        clock.now += 1

        changed = await new_password_by(route)
        refreshed = await thief.post(REFRESH)

        assert changed.status_code == 200, changed.text
        assert api_error(refreshed) == REFUSED
        assert deleted_as_set(refreshed)
        assert not SESSION_COOKIES & set(thief.cookies.keys())

    @BOTH
    async def test_nor_can_one_renewed_before(self, site, people, clock, new_password_by, route):
        """Every token of the chain is refused, not only the one of the sign-in."""
        thief, login = await signed_in(site, people.merchant)
        clock.now += 1
        assert (await thief.post(REFRESH)).status_code == 200
        latest = thief.cookies.get("ssp_refresh_token")
        clock.now += 1

        await new_password_by(route)
        answers = [await holding(site, token).post(REFRESH) for token in (login["refresh_token"], latest)]

        assert [api_error(answer) for answer in answers] == [REFUSED] * 2

    @BOTH
    async def test_a_session_opened_after_can(self, site, people, clock, new_password_by, route):
        await new_password_by(route)
        clock.now += 1

        browser = site.browser()
        login = await browser.post(LOGIN, json={"email": people.merchant.email, "password": NEW_PASSWORD})
        refreshed = [await browser.post(REFRESH), await browser.post(REFRESH)]

        assert login.status_code == 200, login.text
        assert [response.status_code for response in refreshed] == [200, 200], refreshed[0].text

    @BOTH
    async def test_another_account_keeps_its_sessions(self, site, people, clock, new_password_by, route):
        colleague, _ = await signed_in(site, people.other)
        clock.now += 1

        await new_password_by(route)

        assert (await colleague.post(REFRESH)).status_code == 200

    @BOTH
    async def test_the_access_token_is_not_ended(self, site, people, clock, new_password_by, route):
        """The documented limit: an access token is valid until it expires (60 minutes), as after Sign Out."""
        _, login = await signed_in(site, people.merchant)
        clock.now += 1

        await new_password_by(route)
        me = await site.browser(Authorization=f"Bearer {login['access_token']}").get(ME)

        assert (me.status_code, me.json()["email"]) == (200, people.merchant.email)

    async def test_a_reset_signs_nobody_in(self, new_password_by):
        response = await new_password_by("reset")

        assert (response.status_code, response.json()) == (200, {"message": "Password reset successfully"})
        assert set_cookies(response) == {}

    @BOTH
    async def test_nothing_of_it_is_logged(self, site, people, clock, new_password_by, caplog, route):
        caplog.set_level(logging.DEBUG)
        caplog.set_level(logging.INFO, logger="aiosqlite")  # it prints every statement's values at DEBUG
        thief, login = await signed_in(site, people.merchant)
        clock.now += 1

        await new_password_by(route)
        await thief.post(REFRESH)

        [refusal] = [line for line in logged(caplog).splitlines() if line.startswith("Refused a refresh token")]
        assert str(people.merchant.id) in refusal and "password" in refusal
        for secret in (login["refresh_token"], login["access_token"], PASSWORD, NEW_PASSWORD):
            assert secret not in logged(caplog)


class TestTokensWithoutAnIssueTime:
    """Refresh tokens minted before 2026-12-11 have no iat."""

    async def test_refused_once_the_password_was_changed(self, site, people, new_password_by):
        old = old_refresh_token(people.merchant)

        await new_password_by("reset")
        refreshed = await holding(site, old).post(REFRESH)

        assert api_error(refreshed) == REFUSED
        assert deleted_as_set(refreshed)

    async def test_accepted_while_it_was_not(self, site, people, new_password_by):
        await new_password_by("reset")

        refreshed = await holding(site, old_refresh_token(people.other)).post(REFRESH)

        assert refreshed.status_code == 200, refreshed.text


# ---------------------------------------------------------------------------
# The caller of a change
# ---------------------------------------------------------------------------


class TestTheCallerOfAChange:
    async def test_stays_signed_in(self, site, people, clock, new_password_by):
        """In a new session, whose cookies are set as a sign-in sets them."""
        browser, login = await signed_in(site, people.merchant)
        clock.now += 1

        changed = await new_password_by("change", browser)
        renewed = [await browser.post(REFRESH), await browser.post(REFRESH)]

        assert (changed.status_code, changed.json()) == (200, {"message": "Password changed successfully"})
        assert {name: cookie_attributes(header) for name, header in set_cookies(changed).items()} == {
            name: {"httponly": "", "path": path, "samesite": "none", "secure": "", "max-age": str(age)}
            for name, path, age in (
                ("ssp_access_token", "/", 60 * 60),
                ("ssp_refresh_token", "/", 7 * 24 * 60 * 60),
                ("ssp_browser", LOGIN, 180 * 24 * 60 * 60),
            )
        }
        assert [response.status_code for response in renewed] == [200, 200], renewed[0].text
        assert claims(renewed[0].json()["refresh_token"])["fid"] != claims(login["refresh_token"])["fid"]

    async def test_a_copy_of_the_callers_own_token_ends_too(self, site, people, clock, new_password_by):
        browser, login = await signed_in(site, people.merchant)
        clock.now += 1

        await new_password_by("change", browser)

        assert api_error(await holding(site, login["refresh_token"]).post(REFRESH)) == REFUSED

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param({"current_password": "a-guess", "new_password": NEW_PASSWORD}, id="wrong-password"),
            pytest.param({"current_password": PASSWORD, "new_password": "short"}, id="unusable-new-one"),
            pytest.param({"current_password": PASSWORD, "new_password": f"{NEW_PASSWORD}\x00"}, id="nul"),
            pytest.param({"current_password": PASSWORD, "new_password": "password123"}, id="common"),
        ],
    )
    async def test_a_refused_change_ends_nothing(self, site, people, store, clock, body):
        browser, _ = await signed_in(site, people.merchant)
        clock.now += 1

        response = await browser.post(CHANGE, json=body)

        assert response.status_code == 400
        assert set_cookies(response) == {}
        assert store.calls == []
        assert (await browser.post(REFRESH)).status_code == 200


# ---------------------------------------------------------------------------
# When Redis cannot be asked
# ---------------------------------------------------------------------------


class TestWhenTheStoreCannotBeAsked:
    async def test_a_reset_changes_nothing_and_its_link_stays_usable(
        self, site, people, store, clock, reset_token, caplog
    ):
        caplog.set_level(logging.DEBUG)
        body = {"token": reset_token(people.merchant), "new_password": NEW_PASSWORD}
        store.down = True

        refused = await site.browser().post(RESET, json=body)
        old_password_works = await signs_in(site, people.merchant, PASSWORD)
        records = list(caplog.records)
        store.down = False
        again = await site.browser().post(RESET, json=body)

        assert api_error(refused) == NOT_CHANGED
        assert old_password_works
        assert (again.status_code, again.json()) == (200, {"message": "Password reset successfully"})
        assert await signs_in(site, people.merchant, NEW_PASSWORD)
        # Answered, not raised: no error event, and one warning that names no host.
        assert [record for record in records if record.levelno >= logging.ERROR] == []
        assert len([record for record in records if record.levelno == logging.WARNING]) == 1
        assert REDIS_HOST not in logged(caplog)

    async def test_a_change_changes_nothing_and_keeps_every_session(self, site, people, store, new_password_by):
        browser, _ = await signed_in(site, people.merchant)
        other, _ = await signed_in(site, people.merchant)
        store.down = True

        refused = await new_password_by("change", browser)
        store.down = False

        assert api_error(refused) == NOT_CHANGED
        assert set_cookies(refused) == {}
        assert await signs_in(site, people.merchant, PASSWORD)
        assert not await signs_in(site, people.merchant, NEW_PASSWORD)
        assert [(await each.post(REFRESH)).status_code for each in (browser, other)] == [200, 200]

    @pytest.mark.parametrize("problem", ["down", "not-a-time"])
    async def test_refresh_renews_nothing_and_keeps_the_cookies(
        self, site, people, store, clock, new_password_by, problem
    ):
        browser, _ = await signed_in(site, people.merchant)
        await new_password_by("reset")
        store.down = problem == "down"
        store.entries[f"{VALID_AFTER_KEY}{people.merchant.id}"] = ("yesterday", float("inf"))

        response = await browser.post(REFRESH)

        assert api_error(response) == UNAVAILABLE
        assert set_cookies(response) == {}
        assert set(browser.cookies.keys()) >= SESSION_COOKIES

    @BOTH
    async def test_a_second_record_that_cannot_be_written(
        self, site, people, store, clock, new_password_by, caplog, route
    ):
        """The password is stored by then: the answer says so, and the first record ends the sessions before it."""
        caplog.set_level(logging.WARNING)
        thief, _ = await signed_in(site, people.merchant)
        caller, _ = await signed_in(site, people.merchant)
        clock.now += 1
        real_set = store.set

        async def once(*args, **kwargs):
            result = await real_set(*args, **kwargs)
            store.down = True
            return result

        store.set = once
        changed = await new_password_by(route, caller)
        store.down = False

        assert changed.status_code == 200, changed.text
        assert await signs_in(site, people.merchant, NEW_PASSWORD)
        assert api_error(await thief.post(REFRESH)) == REFUSED
        if route == "change":
            assert (await caller.post(REFRESH)).status_code == 200
        assert "ConnectionError" in caplog.records[0].getMessage()
        assert str(people.merchant.id) in caplog.records[0].getMessage()
        assert REDIS_HOST not in logged(caplog)


# ---------------------------------------------------------------------------
# At the same moment
# ---------------------------------------------------------------------------


class TestAtTheSameMoment:
    @pytest.fixture(autouse=True)
    def patience(self, revocation, monkeypatch):
        """These tests run whole requests inside one command of the store, longer than it may take."""
        monkeypatch.setattr(revocation, "STORE_CALL_TIMEOUT_SECONDS", 60)

    async def test_a_refresh_that_read_the_records_before_the_reset(self, site, people, store, clock, new_password_by):
        """
        The refresh reads "no record", the reset runs, and the refresh mints its token a second
        later. The token is dated when the refresh began to read, so the record refuses it.
        """
        thief, _ = await signed_in(site, people.merchant)
        real_mget = store.mget

        async def overtaken(*names):
            store.mget = real_mget
            answer = await real_mget(*names)
            clock.now += 1
            assert (await new_password_by("reset")).status_code == 200
            clock.now += 1
            return answer

        store.mget = overtaken
        renewed = await thief.post(REFRESH)
        again = await thief.post(REFRESH)

        assert renewed.status_code == 200, renewed.text
        assert marks(store)
        assert api_error(again) == REFUSED

    @BOTH
    async def test_a_refresh_between_the_records_time_and_its_writing(
        self, site, people, store, clock, new_password_by, route
    ):
        """
        The first record's time is taken, a second passes, a refresh finds no record and mints a
        token, then the record is written. The one after the password is later than that token.
        """
        thief, _ = await signed_in(site, people.merchant)
        caller, _ = await signed_in(site, people.merchant)
        renewed = []
        real_set = store.set

        async def late(*args, **kwargs):
            store.set = real_set
            clock.now += 1
            renewed.append(await thief.post(REFRESH))
            clock.now += 1
            return await real_set(*args, **kwargs)

        store.set = late
        changed = await new_password_by(route, caller)

        assert changed.status_code == 200, changed.text
        assert [response.status_code for response in renewed] == [200]
        assert api_error(await thief.post(REFRESH)) == REFUSED

    @BOTH
    async def test_a_sign_in_with_the_old_password_before_the_new_one_is_stored(
        self, site, people, store, clock, new_password_by, route
    ):
        """The old password still works while the first record is written: that session ends as well."""
        caller, _ = await signed_in(site, people.merchant)
        thief = site.browser()
        real_set = store.set

        async def overtaken(*args, **kwargs):
            store.set = real_set
            result = await real_set(*args, **kwargs)
            clock.now += 1
            login = await thief.post(LOGIN, json={"email": people.merchant.email, "password": PASSWORD})
            assert login.status_code == 200, login.text
            clock.now += 1
            return result

        store.set = overtaken
        changed = await new_password_by(route, caller)

        assert changed.status_code == 200, changed.text
        assert set(thief.cookies.keys()) >= SESSION_COOKIES
        assert api_error(await thief.post(REFRESH)) == REFUSED

    async def test_a_sign_in_that_read_the_old_password_before(
        self, site, people, store, clock, auth_routes, monkeypatch
    ):
        """Checking a password takes a quarter of a second: the token is dated before the account was read."""
        real_verify = auth_routes.verify_password

        def overtaken(password, hashed):
            correct = real_verify(password, hashed)
            clock.now += 1
            store.entries[f"{VALID_AFTER_KEY}{people.merchant.id}"] = (clock.now, float("inf"))
            clock.now += 1
            return correct

        monkeypatch.setattr(auth_routes, "verify_password", overtaken)
        thief, _ = await signed_in(site, people.merchant)

        assert api_error(await thief.post(REFRESH)) == REFUSED

    @BOTH
    async def test_a_session_of_the_same_second(self, site, people, clock, new_password_by, route):
        """The times have fractions: a session opened a moment before ends, the caller's does not."""
        thief, _ = await signed_in(site, people.merchant)
        caller, _ = await signed_in(site, people.merchant)
        clock.now += 0.2

        changed = await new_password_by(route, caller)

        assert changed.status_code == 200, changed.text
        assert api_error(await thief.post(REFRESH)) == REFUSED
        if route == "change":
            clock.now += 0.2
            assert (await caller.post(REFRESH)).status_code == 200


class TestTwoNewPasswordsAtTheSameMoment:
    """The second request had checked the old password, or its link, before the first one's was stored."""

    LATE_PASSWORD = "Third-Horse-9"

    @pytest.fixture
    def overtaken(self, monkeypatch):
        """overtaken(routes, first): `first()` runs right before the next new password of `routes` is stored."""

        def overtake(routes, first):
            real = routes.store_new_password

            async def late(*args, **kwargs):
                monkeypatch.setattr(routes, "store_new_password", real)
                await first()
                return await real(*args, **kwargs)

            monkeypatch.setattr(routes, "store_new_password", late)

        return overtake

    async def test_a_change_with_the_old_password_does_not_undo_a_reset(
        self, site, people, clock, new_password_by, users_routes, overtaken
    ):
        """The thief knows the old password; the owner's new one stays, and the thief gets no session."""
        thief, _ = await signed_in(site, people.merchant)
        clock.now += 1

        async def reset():
            assert (await new_password_by("reset")).status_code == 200
            clock.now += 1

        overtaken(users_routes, reset)
        change = await thief.post(CHANGE, json={"current_password": PASSWORD, "new_password": self.LATE_PASSWORD})

        assert change.status_code == 400, change.text
        assert change.json() == {"detail": "Current password is incorrect"}
        assert set_cookies(change) == {}
        assert await signs_in(site, people.merchant, NEW_PASSWORD)
        assert api_error(await thief.post(REFRESH)) == REFUSED

    async def test_a_reset_link_does_not_undo_a_change(
        self, site, people, clock, new_password_by, reset_token, auth_routes, overtaken
    ):
        """And the session of the change's caller goes on."""
        caller, _ = await signed_in(site, people.merchant)
        clock.now += 1

        async def change():
            assert (await new_password_by("change", caller)).status_code == 200
            clock.now += 1

        overtaken(auth_routes, change)
        body = {"token": reset_token(people.merchant), "new_password": self.LATE_PASSWORD}
        reset = await site.browser().post(RESET, json=body)

        assert (reset.status_code, reset.json()) == (400, {"detail": "Invalid or expired reset token"})
        assert await signs_in(site, people.merchant, NEW_PASSWORD)
        assert (await caller.post(REFRESH)).status_code == 200


# ---------------------------------------------------------------------------
# core.token_revocation
# ---------------------------------------------------------------------------


class TestTheRecord:
    async def test_it_lasts_a_refresh_tokens_lifetime_and_a_minute(self, revocation, store, clock):
        """Every refresh token older than the record has expired by then."""
        await revocation.end_sessions("an-account")

        assert store.calls == [("SET", f"{VALID_AFTER_KEY}an-account", clock.now, WEEK_AND_A_MINUTE)]
        store.now = WEEK_AND_A_MINUTE - 1
        assert (await revocation.read_marks("a-family", "an-account")).valid_after == clock.now
        store.now = WEEK_AND_A_MINUTE
        assert (await revocation.read_marks("a-family", "an-account")).valid_after is None

    async def test_a_refresh_asks_the_store_once(self, site, people, store, clock, new_password_by):
        browser, login = await signed_in(site, people.merchant)
        store.calls.clear()

        assert (await browser.post(REFRESH)).status_code == 200
        old = old_refresh_token(people.other)
        assert (await holding(site, old).post(REFRESH)).status_code == 200

        family = claims(login["refresh_token"])["fid"]
        assert store.calls == [
            ("MGET", f"{FAMILY_KEY}{family}", f"{VALID_AFTER_KEY}{people.merchant.id}"),
            ("MGET", f"{FAMILY_KEY}{legacy_family(old)}", f"{VALID_AFTER_KEY}{people.other.id}"),
        ]

    @pytest.mark.parametrize(
        ("token", "ended"),
        [
            pytest.param({"iat": 999}, True, id="before"),
            pytest.param({"iat": 999.9}, True, id="a-moment-before"),
            pytest.param({"iat": 1000}, False, id="the-same-time"),
            pytest.param({"iat": 1001}, False, id="after"),
            pytest.param({}, True, id="none"),
            pytest.param({"iat": None}, True, id="null"),
            pytest.param({"iat": "1001"}, True, id="text"),
            pytest.param({"iat": True}, True, id="true"),
        ],
    )
    def test_which_tokens_it_ends(self, revocation, token, ended):
        assert revocation.issued_before(token, 1000) is ended
        assert revocation.issued_before(token, None) is False
