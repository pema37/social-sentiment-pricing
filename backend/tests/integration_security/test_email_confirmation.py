"""
BUG-914 (2026-12-29): an address is confirmed with a link before an alert e-mail goes to it.

An account takes any address, somebody else's too, and its alert e-mails went there: up to 20 a day,
with names of products and competitors that the account holder chose.

What is checked, on the real routes, services, limits and dispatch task, and a real AsyncSession on
in-memory SQLite:

  * the link: what its token is good for, which tokens are refused (a 400, never a 401), and that a
    change of the address or a closing of the account at the same moment is not missed;
  * when a link is sent: after registration, after a change of the address, on request, and in place
    of an alert e-mail that is held back; and that nothing else fails when none can be sent;
  * the e-mail: one fixed text with nothing of the account in it, and no word of it in the logs;
  * the limits: three an hour and five a day to one address, one reminder a week for one account;
  * no database connection is held while SendGrid answers.

That a password reset confirms the address too is in tests/test_r3_mail_b_reset_flow.py. SendGrid is
`outbox`, which keeps each message; it, the accounts and the routes come from
test_account_changes_need_the_password.py, so the tests' parameters of the same names are no
redefinition.
"""

# ruff: noqa: F811

import hashlib
import importlib
import json
import logging
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, false
from sqlalchemy.ext.asyncio import AsyncSession

from tests.integration_security.test_account_changes_need_the_password import (  # noqa: F401  fixtures and helpers
    FORGOT,
    FRONTEND,
    LOGIN,
    NEW,
    NOTICE_CATEGORY,
    OLD,
    PASSWORD,
    RESET_CATEGORY,
    USERS_ME,
    account,
    auth_routes,
    outbox,
    password_hash,
    session_store,
    site,
    users_routes,
)
from tests.integration_security.test_jobs_of_closed_accounts import everything  # noqa: F401  a fixture
from tests.integration_security.test_r3b_authfix_refresh_tokens import NESTED

# The first test pays for importing the application modules.
pytestmark = pytest.mark.timeout(300)

REGISTER = "/api/v1/auth/register"
CONFIRM = "/api/v1/auth/confirm-email"
AUTH_ME = "/api/v1/auth/me"
REFRESH = "/api/v1/auth/refresh"
RESET = "/api/v1/auth/reset-password"
REQUEST = f"{USERS_ME}/email-confirmation"

CONFIRMATION_CATEGORY = "email_confirmation"
ALERT_CATEGORY = "alert"

CONFIRMED = (200, {"message": "E-mail address confirmed"})
REFUSED = (400, "This confirmation link is not valid any more")
NOT_CONFIRMED = (
    "The e-mail address is not confirmed. Open the link in the confirmation e-mail; "
    "Settings, Notifications sends a new one."
)
PRODUCT = "Very cheap watches"  # what a stranger would read in an alert e-mail


def token_in(message: dict) -> str:
    """The token of the one link in the text of a confirmation e-mail."""
    text = next(part["value"] for part in message["content"] if part["type"] == "text/plain")
    [link] = [word for word in text.split() if "://" in word]
    assert link.partition("?")[0] == f"{FRONTEND}/confirm-email"
    [token] = parse_qs(urlsplit(link).query)["token"]
    return token


async def confirm(site, token: str) -> tuple[int, dict | str]:
    """What the page answers to the button, in a browser that is not signed in: a refusal by its detail."""
    answer = await site.browser().post(  # json.dumps has a form for half of a surrogate pair
        CONFIRM, content=json.dumps({"token": token}), headers={"Content-Type": "application/json"}
    )
    return answer.status_code, answer.json() if answer.status_code == 200 else answer.json()["detail"]


async def shown(client) -> list[bool]:
    """What the account's holder is told about the address."""
    return [(await client.get(path)).json()["email_verified"] for path in (AUTH_ME, USERS_ME)]


@pytest.fixture(autouse=True)
def fresh_limits(real_application_modules):
    limiter = importlib.import_module("core.rate_limit").limiter
    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def confirmation(real_application_modules):
    return importlib.import_module("services.notification.email_confirmation")


@pytest_asyncio.fixture
async def merchant(site, account):
    """An account from before, whose address nobody has confirmed, and a client signed in to it."""
    user_id = await account(updated_at=datetime.now(UTC) - timedelta(hours=1))
    token = importlib.import_module("core.security").create_access_token({"sub": str(user_id), "role": "USER"})
    return SimpleNamespace(id=user_id, client=site.browser(Authorization=f"Bearer {token}"))


@pytest.fixture
def row(session_factory, tables):
    """row(account id): the account as another session reads it."""

    async def read(user_id):
        async with session_factory() as session:
            return await session.get(tables.User, user_id)

    return read


@pytest.fixture
def meanwhile(sqlite):
    """
    meanwhile(start, values): right before the next statement that starts with `start`, another
    request has set `values` in the account's row. PostgreSQL lets it: each statement of a
    transaction sees what was committed before it.
    """
    done = []

    def arrange(start, values):
        @event.listens_for(sqlite.engine.sync_engine, "before_cursor_execute")
        def run(connection, _cursor, statement, *_):
            if statement.startswith(start) and not done:
                done.append(statement)
                connection.exec_driver_sql(f"UPDATE users SET {values}")

    yield arrange
    assert done, "the statement was never sent: the test proves nothing"


@pytest.fixture
def held(sqlite, outbox):
    """How many transactions were open, each time SendGrid was asked."""
    open_transactions, seen = [], []
    event.listen(sqlite.engine.sync_engine, "begin", lambda _: open_transactions.append(1))
    for ending in ("commit", "rollback"):
        event.listen(sqlite.engine.sync_engine, ending, lambda _: open_transactions.pop())

    def answer():
        seen.append(len(open_transactions))
        return httpx.Response(202)

    outbox.answer = answer
    return seen


def refused():
    return httpx.Response(403, json={"errors": [{"message": f"no mail for {OLD}"}]})


def timed_out():
    raise httpx.ReadTimeout(f"no answer about {OLD}")


def no_connection():
    raise httpx.ConnectError(f"no route for {OLD}")


def no_connection_in_time():
    raise httpx.ConnectTimeout(f"no route for {OLD}")


@contextmanager
def looked_up_too_early(column):
    """The next look for an account by `column` finds none: another request stores it a moment later."""
    real, looks = AsyncSession.execute, []

    async def execute(self, statement, *args, **kwargs):
        if not looks and f"users.{column} = " in str(statement):
            looks.append(column)
            statement = statement.where(false())
        return await real(self, statement, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(AsyncSession, "execute", execute)
        yield
    assert looks == [column]


@pytest.fixture(params=["no key", "no frontend", "refused", "no answer", "unexpected"])
def no_email(request, outbox, settings, monkeypatch):
    """The reasons why no confirmation e-mail goes out."""
    if request.param == "no key":
        monkeypatch.setattr(settings, "SENDGRID_API_KEY", "")
    elif request.param == "no frontend":
        monkeypatch.setattr(settings, "FRONTEND_URL", "http://localhost:3000")
    elif request.param == "unexpected":

        async def explode(**message):
            raise RuntimeError(f"cannot send {message}")

        monkeypatch.setattr(importlib.import_module("services.notification.sendgrid_client"), "send_mail", explode)
    else:
        outbox.answer = refused if request.param == "refused" else timed_out
    return request.param


# ---------------------------------------------------------------------------
# The link
# ---------------------------------------------------------------------------


class TestTheLink:
    async def test_a_new_account_confirms_its_address(self, site, outbox):
        body = {"email": "New.Shop@Example.com", "password": PASSWORD, "full_name": PRODUCT}
        registered = await site.browser().post(REGISTER, json=body)
        assert (registered.status_code, registered.json()["email_verified"]) == (201, False)
        assert outbox.sent == [(CONFIRMATION_CATEGORY, "new.shop@example.com")]
        client = site.browser(Origin=FRONTEND)
        assert (await client.post(LOGIN, json={"email": body["email"], "password": PASSWORD})).status_code == 200
        assert await shown(client) == [False, False]

        assert await confirm(site, token_in(outbox.messages[0])) == CONFIRMED

        assert await shown(client) == [True, True]
        assert (await client.patch(USERS_ME, json={"full_name": "The Shop"})).json()["email_verified"] is True

    async def test_an_administrator_sees_whose_address_is_confirmed(self, site, account, merchant, confirmation):
        admin = await account("admin@example.com", role="ADMIN")
        token = importlib.import_module("core.security").create_access_token({"sub": str(admin), "role": "ADMIN"})
        client = site.browser(Authorization=f"Bearer {token}")

        assert await confirm(site, confirmation.create_confirmation_token(merchant.id, OLD)) == CONFIRMED

        listed = (await client.get("/api/v1/users/")).json()["items"]
        assert {user["email"]: user["email_verified"] for user in listed} == {OLD: True, "admin@example.com": False}
        assert (await client.get(f"/api/v1/users/{merchant.id}")).json()["email_verified"] is True

    async def test_opening_it_twice_is_fine(self, site, merchant, confirmation, row):
        token = confirmation.create_confirmation_token(merchant.id, OLD)

        assert await confirm(site, token) == CONFIRMED
        since = (await row(merchant.id)).email_verified_at
        assert await confirm(site, token) == CONFIRMED

        assert (await row(merchant.id)).email_verified_at == since
        assert timedelta(0) < datetime.now(UTC) - since < timedelta(minutes=5)

    async def test_every_other_token_is_refused(self, site, merchant, confirmation, row):
        security = importlib.import_module("core.security")
        good = confirmation.create_confirmation_token(merchant.id, OLD)
        claims = security.jwt.get_unverified_claims(good)
        session = {"sub": str(merchant.id), "role": "USER"}
        now = int(time.time())
        assert claims["exp"] - now == pytest.approx(3 * 24 * 60 * 60, abs=60), "good for three days"

        def signed(key=security.SECRET_KEY, **changes):
            content = {name: value for name, value in {**claims, **changes}.items() if value is not None}
            return security.jwt.encode(content, key, algorithm=security.ALGORITHM)

        tokens = {
            "damaged": good[:-4] + ("AAAA" if good[-4:] != "AAAA" else "BBBB"),
            "expired": signed(exp=now - 1),
            "never expiring": signed(exp=None),
            "signed with another key": signed("another-secret-key-of-at-least-32-characters"),
            "an access token": security.create_access_token(session),
            "a refresh token": security.create_refresh_token(session),
            "a reset token": security.create_reset_token(str(merchant.id)),
            "a reset token mailed to the address": confirmation.for_address(
                security.create_reset_token(str(merchant.id)), OLD
            ),
            "of no kind": signed(type=None),
            "for an account that does not exist": confirmation.create_confirmation_token(uuid4(), OLD),
            "for no account": signed(sub="no-id"),
            "for another address": confirmation.create_confirmation_token(merchant.id, NEW),
            "not a token": "not-a-token",
            "empty": "",
            "a NUL": "\x00",
            "no UTF-8 form": "\ud800",
            "a header nested too deep": NESTED,
        }

        answers = {what: await confirm(site, token) for what, token in tokens.items()}

        assert answers == dict.fromkeys(tokens, REFUSED)
        assert (await row(merchant.id)).email_verified_at is None
        assert await confirm(site, good) == CONFIRMED  # nothing else was wrong

    async def test_a_closed_account_confirms_nothing(self, site, account, confirmation, row):
        user_id = await account(is_active=False)

        assert await confirm(site, confirmation.create_confirmation_token(user_id, OLD)) == REFUSED

        assert (await row(user_id)).email_verified_at is None

    @pytest.mark.parametrize("change", [f"email = '{NEW}'", "is_active = 0"], ids=["address", "closed"])
    async def test_an_account_that_changes_while_its_link_is_opened(
        self, site, merchant, confirmation, row, meanwhile, change
    ):
        """After the row was read, and before it is written: the write itself has to look."""
        meanwhile("UPDATE users SET", change)

        assert await confirm(site, confirmation.create_confirmation_token(merchant.id, OLD)) == REFUSED

        assert (await row(merchant.id)).email_verified_at is None

    async def test_its_token_opens_nothing_else(self, site, merchant, confirmation):
        token = confirmation.create_confirmation_token(merchant.id, OLD)

        assert (await site.browser(Authorization=f"Bearer {token}").get(USERS_ME)).status_code == 401
        assert (await site.browser().post(REFRESH, json={"refresh_token": token})).status_code == 401
        body = {"token": token, "new_password": "another-passphrase"}
        assert (await site.browser().post(RESET, json=body)).status_code == 400

    async def test_nobody_reads_the_address_in_it(self, confirmation):
        """The link is in the browser's history, and on the servers it passes."""
        security = importlib.import_module("core.security")
        claims = security.jwt.get_unverified_claims(confirmation.create_confirmation_token(uuid4(), OLD))

        assert OLD.split("@")[0] not in json.dumps(claims)
        for digest in (hashlib.sha256, hashlib.sha1, hashlib.md5):  # which a list of addresses would find
            assert digest(OLD.encode()).hexdigest()[:16] not in json.dumps(claims)

    async def test_it_leaves_a_reset_link_usable(self, site, merchant, outbox, confirmation):
        """A reset link dies with any later change of the account (users.updated_at)."""
        await site.browser().post(FORGOT, json={"email": OLD})
        assert outbox.sent == [(RESET_CATEGORY, OLD)]
        text = outbox.messages[0]["content"][0]["value"]
        [link] = [word for word in text.split() if "/reset-password?" in word]
        [reset_token] = parse_qs(urlsplit(link).query)["token"]

        assert await confirm(site, confirmation.create_confirmation_token(merchant.id, OLD)) == CONFIRMED

        body = {"token": reset_token, "new_password": "another-passphrase"}
        assert (await site.browser().post(RESET, json=body)).status_code == 200

    @pytest.mark.parametrize("body", [{}, {"token": None}, {"token": ["s3cret-typed"]}, ["s3cret-typed"]])
    async def test_a_request_without_a_token(self, site, body):
        answer = await site.browser().post(CONFIRM, json=body)

        assert answer.status_code == 422, answer.text
        assert "s3cret" not in answer.text

    async def test_five_a_minute(self, site):
        browser = site.browser()

        answers = [(await browser.post(CONFIRM, json={"token": "x"})).status_code for _ in range(6)]

        assert answers == [400] * 5 + [429]


# ---------------------------------------------------------------------------
# When a link is sent
# ---------------------------------------------------------------------------


class TestAfterAChangeOfTheAddress:
    async def change(self, merchant, address):
        body = {"email": address, "current_password": PASSWORD}
        answer = await merchant.client.patch(USERS_ME, json=body)
        assert answer.status_code == 200, answer.text
        return answer.json()

    async def test_the_new_one_is_unconfirmed_and_so_is_the_old_one_again(self, site, merchant, outbox, confirmation):
        old_link = confirmation.create_confirmation_token(merchant.id, OLD)
        assert await confirm(site, old_link) == CONFIRMED

        assert (await self.change(merchant, NEW))["email_verified"] is False
        assert outbox.sent == [(NOTICE_CATEGORY, OLD), (CONFIRMATION_CATEGORY, NEW)]
        assert await shown(merchant.client) == [False, False]
        assert await confirm(site, old_link) == REFUSED
        assert await confirm(site, token_in(outbox.messages[1])) == CONFIRMED

        assert (await self.change(merchant, OLD))["email_verified"] is False
        assert outbox.sent[2:] == [(NOTICE_CATEGORY, NEW), (CONFIRMATION_CATEGORY, OLD)]
        assert await shown(merchant.client) == [False, False]
        assert await confirm(site, token_in(outbox.messages[1])) == REFUSED
        assert await confirm(site, old_link) == CONFIRMED  # it went to the address the account has

    async def test_a_link_to_the_old_one_opened_while_it_is_changed(self, merchant, row, meanwhile):
        """The account was read before: the change has to take off a mark it has not seen."""
        meanwhile("UPDATE users SET email=", "email_verified_at = '2026-12-29 12:00:00.000000'")

        await self.change(merchant, NEW)

        assert (await row(merchant.id)).email_verified_at is None

    async def test_other_changes_leave_it_confirmed(self, site, merchant, outbox, confirmation):
        await confirm(site, confirmation.create_confirmation_token(merchant.id, OLD))

        for body in ({"email": OLD.upper()}, {"full_name": "Mia M.", "username": "mia"}):
            assert (await merchant.client.patch(USERS_ME, json=body)).json()["email_verified"] is True
        body = {"current_password": PASSWORD, "new_password": "another-passphrase"}
        assert (await merchant.client.post(f"{USERS_ME}/change-password", json=body)).status_code == 200

        assert await shown(merchant.client) == [True, True]
        assert outbox.sent == []

    async def test_a_new_password_confirms_nothing(self, merchant):
        """Only one set through a link from an e-mail does."""
        body = {"current_password": PASSWORD, "new_password": "another-passphrase"}
        assert (await merchant.client.post(f"{USERS_ME}/change-password", json=body)).status_code == 200

        assert await shown(merchant.client) == [False, False]

    async def test_it_holds_when_no_email_can_be_sent(self, merchant, row, no_email):
        await self.change(merchant, NEW)

        assert (await row(merchant.id)).email == NEW


class TestAfterRegistration:
    async def test_it_holds_when_no_email_can_be_sent(self, site, no_email):
        body = {"email": NEW, "password": PASSWORD, "full_name": "Mia Merchant"}

        answer = await site.browser().post(REGISTER, json=body)

        assert (answer.status_code, answer.json()["email"]) == (201, NEW), answer.text
        assert (await site.browser(Origin=FRONTEND).post(LOGIN, json=body)).status_code == 200

    async def test_the_answer_is_what_is_stored(self, site, row):
        answer = await site.browser().post(REGISTER, json={"email": NEW, "password": PASSWORD})

        user = await row(UUID(answer.json()["id"]))
        stored = importlib.import_module("schemas.auth").UserResponse.model_validate(user)
        assert answer.json() == stored.model_dump(mode="json")

    async def test_a_refused_registration_sends_none(self, site, merchant, outbox):
        answer = await site.browser().post(REGISTER, json={"email": OLD, "password": PASSWORD})

        assert answer.status_code == 400
        assert outbox.sent == []

    async def test_two_at_the_same_moment_make_one_account(self, site, merchant, outbox):
        """The second one was a 503, and a "Database Error" alert to the operators."""
        with looked_up_too_early("email"):
            answer = await site.browser().post(REGISTER, json={"email": OLD, "password": PASSWORD})

        assert (answer.status_code, answer.json()["detail"]) == (400, "User already exists")
        assert outbox.sent == []

    async def test_an_address_taken_at_the_same_moment_is_refused(self, merchant, account, outbox, row):
        await account(NEW)
        before = (await row(merchant.id)).model_dump()

        with looked_up_too_early("email"):
            answer = await merchant.client.patch(USERS_ME, json={"email": NEW, "current_password": PASSWORD})

        assert (answer.status_code, answer.json()["detail"]) == (400, "Email already in use")
        assert (await row(merchant.id)).model_dump() == before
        assert outbox.sent == []


class TestOnRequest:
    async def test_it_is_sent_until_the_address_is_confirmed(self, site, merchant, outbox):
        answer = await merchant.client.post(REQUEST)
        assert (answer.status_code, answer.json()) == (200, {"status": "sent"})
        assert outbox.sent == [(CONFIRMATION_CATEGORY, OLD)]

        assert await confirm(site, token_in(outbox.messages[0])) == CONFIRMED

        answer = await merchant.client.post(REQUEST)
        assert (answer.status_code, answer.json()) == (200, {"status": "already_confirmed"})
        assert len(outbox.messages) == 1

    async def test_it_needs_a_session(self, site, merchant, outbox):
        assert (await site.browser().post(REQUEST)).status_code == 401
        assert outbox.sent == []

    async def test_an_account_gets_three_an_hour_for_an_address(self, site, merchant, outbox):
        answers = [await merchant.client.post(REQUEST) for _ in range(4)]

        assert [answer.status_code for answer in answers] == [200, 200, 200, 429]
        assert "confirmation e-mails" in answers[3].json()["detail"]
        assert outbox.sent == [(CONFIRMATION_CATEGORY, OLD)] * 3
        for address in (NEW, OLD):  # and back
            body = {"email": address, "current_password": PASSWORD}
            assert (await merchant.client.patch(USERS_ME, json=body)).status_code == 200
        assert outbox.sent[3:] == [(NOTICE_CATEGORY, OLD), (CONFIRMATION_CATEGORY, NEW), (NOTICE_CATEGORY, NEW)]

    @pytest.mark.parametrize("failure", [refused, no_connection, no_connection_in_time])
    async def test_one_that_never_left_does_not_count(self, confirmation, outbox, failure):
        """The others do: it took them back too (BUG-840)."""
        account_id, sending = uuid4(), confirmation.Sending

        async def outcomes(times):
            return [await confirmation.send_confirmation_email(account_id, OLD) for _ in range(times)]

        assert await outcomes(1) == [sending.SENT]
        good, outbox.answer = outbox.answer, failure
        assert await outcomes(4) == [sending.REFUSED] * 4
        outbox.answer = good

        assert await outcomes(3) == [sending.SENT, sending.SENT, sending.TOO_MANY]

    async def test_one_that_may_have_gone_out_does(self, confirmation, outbox):
        outbox.answer = timed_out
        account_id = uuid4()

        outcomes = [await confirmation.send_confirmation_email(account_id, OLD) for _ in range(4)]

        assert outcomes == [confirmation.Sending.UNKNOWN] * 3 + [confirmation.Sending.TOO_MANY]

    async def test_a_client_gets_ten_an_hour_whatever_it_registers(self, site, outbox, monkeypatch):
        rate_limit = importlib.import_module("core.rate_limit")
        monkeypatch.setattr(rate_limit, "CONFIRMATION_CLIENT_LIMIT", "2/hour")  # 3 registrations a minute are allowed
        browser = site.browser()  # each of them is a visitor of its own
        for number in range(3):
            body = {"email": f"person{number}@example.com", "password": PASSWORD}
            assert (await browser.post(REGISTER, json=body)).status_code == 201

        assert len(outbox.sent) == 2

    async def test_a_503_when_no_email_can_be_sent(self, merchant, outbox, no_email, settings, monkeypatch):
        answer = await merchant.client.post(REQUEST)

        assert answer.status_code == 503, answer.text
        assert "confirmation e-mail" in answer.json()["detail"]
        assert OLD not in answer.text
        if no_email in ("no key", "no frontend"):  # nothing was tried, so nothing is counted
            monkeypatch.setattr(settings, "SENDGRID_API_KEY", "SG.test-key-never-real")
            monkeypatch.setattr(settings, "FRONTEND_URL", FRONTEND)
            assert [(await merchant.client.post(REQUEST)).status_code for _ in range(4)] == [200, 200, 200, 429]

    async def test_none_when_the_counter_fails(self, merchant, outbox, monkeypatch, caplog):
        def broken(*_args, **_kwargs):
            raise ConnectionError(f"redis://:password@redis.internal is down while counting {OLD}")

        storage = importlib.import_module("core.rate_limit").limiter.limiter.storage
        monkeypatch.setattr(storage, "acquire_entry", broken)

        assert (await merchant.client.post(REQUEST)).status_code == 429

        assert outbox.sent == []
        assert "ConnectionError" in caplog.text
        assert OLD not in caplog.text and "redis.internal" not in caplog.text


async def test_no_transaction_is_open_while_sendgrid_answers(site, merchant, outbox, held):
    """Each request keeps its session until its background tasks are done, and with it the connection."""
    assert (await site.browser().post(REGISTER, json={"email": "a@example.com", "password": PASSWORD})).is_success
    assert (await merchant.client.post(REQUEST)).is_success
    assert (await merchant.client.patch(USERS_ME, json={"email": NEW, "current_password": PASSWORD})).is_success

    assert [category for category, _ in outbox.sent] == [
        CONFIRMATION_CATEGORY,
        CONFIRMATION_CATEGORY,
        NOTICE_CATEGORY,
        CONFIRMATION_CATEGORY,
    ]
    assert held == [0, 0, 0, 0]


# ---------------------------------------------------------------------------
# The e-mail
# ---------------------------------------------------------------------------


class TestTheEmail:
    async def test_what_it_says(self, confirmation, outbox):
        await confirmation.send_confirmation_email(uuid4(), OLD)

        (message,) = outbox.messages
        assert message["personalizations"] == [{"to": [{"email": OLD}]}]
        assert message["subject"] == "Confirm your e-mail address for ActualPrice"
        assert message["categories"] == [CONFIRMATION_CATEGORY]
        # Click tracking would send the link through SendGrid's redirect host.
        assert message["tracking_settings"]["click_tracking"]["enable"] is False
        link = f"{FRONTEND}/confirm-email?token={token_in(message)}"
        text, html = (part["value"] for part in message["content"])
        assert f'href="{link}"' in html
        for body in (text, html):
            assert body.count("://") == body.count(link)  # no other link
            assert "alert" in body and "three days" in body
            assert "did not enter" in body and "ignore this e-mail" in body

    async def test_it_is_the_same_whoever_gets_it(self, site, outbox):
        """The account holder chooses nothing a stranger would read in it, the address included."""
        for number, name in enumerate(("Mia Merchant", PRODUCT)):
            body = {"email": f"person{number}@example.com", "password": PASSWORD, "full_name": name}
            assert (await site.browser().post(REGISTER, json=body)).status_code == 201

        without_link = [
            json.dumps([message["subject"], message["content"]]).replace(token_in(message), "")
            for message in outbox.messages
        ]
        assert len(without_link) == 2 and without_link[0] == without_link[1]
        assert PRODUCT not in without_link[1] and "person1" not in without_link[1]

    async def test_neither_address_nor_link_is_logged(self, confirmation, outbox, caplog, capfd, no_email):
        """Nor raised: Sentry gets the local variables of a background task that fails."""
        caplog.set_level(logging.DEBUG)
        tokens = []
        real = confirmation.create_confirmation_token
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(confirmation, "create_confirmation_token", lambda *a: tokens.append(real(*a)) or tokens[-1])
            await confirmation.send_confirmation_email(uuid4(), OLD)

        warnings = [record for record in caplog.records if record.name == confirmation.logger.name]
        assert [record.levelname for record in warnings] == ["WARNING"]
        assert all(record.exc_info is None for record in caplog.records)
        logged = caplog.text + "".join(capfd.readouterr())
        for secret in (OLD, "/confirm-email", *tokens):
            assert secret not in logged

    async def test_a_sent_one_is_logged_by_its_id(self, confirmation, outbox, caplog):
        caplog.set_level(logging.DEBUG)

        await confirmation.send_confirmation_email(uuid4(), OLD)

        assert "message_id=msg-1" in caplog.text
        assert OLD not in caplog.text and token_in(outbox.messages[0]) not in caplog.text


# ---------------------------------------------------------------------------
# The limits
# ---------------------------------------------------------------------------

MINUTE, HOUR, DAY = 60, 3600, 86400
T0 = 1_000_000_000.0  # long past, as in test_ai_budgets.py


@pytest.fixture
def clock(real_application_modules, monkeypatch):
    """The clock of the counters, at T0 until a test moves it (test_ai_budgets.py says why this way)."""
    memory = importlib.import_module("limits.storage.memory")
    limiter = importlib.import_module("core.rate_limit").limiter
    stand_in = SimpleNamespace(now=T0, time=lambda: stand_in.now)
    with monkeypatch.context() as patched:
        patched.setattr(memory, "time", stand_in)
        yield stand_in
        limiter.limiter.storage.timer.join()
        limiter.reset()


class TestTheLimits:
    @pytest.fixture
    def rate_limit(self, real_application_modules):
        return importlib.import_module("core.rate_limit")

    def test_three_an_hour_and_five_a_day(self, rate_limit, clock):
        account_id = uuid4()

        def allowed(times, address=OLD):
            return [rate_limit.confirmation_mail_quota_ok(account_id, address) for _ in range(times)]

        assert allowed(1) == [True]
        clock.now = T0 + 50 * MINUTE
        assert allowed(3) == [True, True, False]
        clock.now = T0 + HOUR + 1  # the first is an hour old, the other two are not
        assert allowed(2, OLD.upper()) == [True, False]
        clock.now = T0 + 3 * HOUR
        assert allowed(2) == [True, False]  # the fifth: what was refused is not counted
        assert allowed(1, "someone.else@example.com") == [True]
        clock.now = T0 + DAY + 1
        assert allowed(2) == [True, False]

    def test_it_is_counted_apart_from_the_reset_emails(self, rate_limit):
        account_id = uuid4()
        assert [rate_limit.reset_mail_quota_ok(OLD) for _ in range(4)] == [True, True, True, False]
        assert [rate_limit.confirmation_mail_quota_ok(account_id, OLD) for _ in range(4)] == [True, True, True, False]

    @staticmethod
    def _who_asks(same):
        """who(number): the account, the address and the visitor of an e-mail; `same` is the same for all of them."""
        account_id = uuid4()
        return lambda number: (
            account_id if same == "account" else uuid4(),
            f"victim+{number}@example.com" if same == "mailbox" else f"person{number}@example.com",
            "203.0.113.7" if same == "client" else f"198.51.100.{number}",
        )

    @pytest.mark.parametrize(
        ("same", "allowed"), [("mailbox", 10), ("account", 10), ("client", 10), ("nothing", 60)], ids=str
    )
    def test_what_one_mailbox_one_account_one_client_and_all_get(self, rate_limit, same, allowed):
        """No limit is of one address only: a stranger got 180 e-mails an hour at other spellings of theirs."""
        who = self._who_asks(same)

        answers = [rate_limit.confirmation_mail_quota_ok(*who(number)) for number in range(allowed + 3)]

        assert answers == [True] * allowed + [False] * 3

    @pytest.mark.parametrize(
        ("same", "allowed"), [("mailbox", 70), ("account", 70), ("client", 10), ("nothing", 70)], ids=str
    )
    def test_one_that_never_left_counts_for_the_visitor_only(self, rate_limit, same, allowed):
        """While SendGrid refused every e-mail, the tries used up the 60 of all accounts (BUG-840)."""
        who = self._who_asks(same)

        def never_leaves(number):
            account_id, address, client = who(number)
            allowed = rate_limit.confirmation_mail_quota_ok(account_id, address, client)
            if allowed:
                rate_limit.take_back_confirmation_mail(account_id, address)
            return allowed

        assert [never_leaves(number) for number in range(70)] == [True] * allowed + [False] * (70 - allowed)

    def test_one_that_a_limit_refuses_uses_up_no_other(self, rate_limit, clock):
        """Once the 60 of a day were sent, three tries used up an account's hour and five its day (BUG-840)."""
        for number in range(60):
            assert rate_limit.confirmation_mail_quota_ok(uuid4(), f"person{number}@example.com")
        account_id = uuid4()

        def allowed(times):
            return [rate_limit.confirmation_mail_quota_ok(account_id, OLD, "203.0.113.7") for _ in range(times)]

        clock.now = T0 + DAY - 10 * MINUTE
        assert allowed(12) == [False] * 12
        clock.now = T0 + DAY + 1
        assert allowed(4) == [True, True, True, False]

    def test_another_account_cannot_use_up_an_addresss_emails(self, rate_limit, clock):
        stranger, owner = uuid4(), uuid4()
        for hour in range(4):
            clock.now = T0 + hour * (HOUR + 1)
            [rate_limit.confirmation_mail_quota_ok(stranger, OLD) for _ in range(3)]
        assert rate_limit.confirmation_mail_quota_ok(stranger, OLD) is False

        assert [rate_limit.confirmation_mail_quota_ok(owner, OLD) for _ in range(4)] == [True, True, True, False]

    @pytest.mark.parametrize(
        ("address", "mailbox"),
        [
            ("A.Person+news@Gmail.com", "aperson@gmail.com"),
            ("aperson@googlemail.com", "aperson@gmail.com"),
            ("a.person+news+1@example.com", "a.person@example.com"),  # elsewhere a dot makes another mailbox
            ("+1@example.com", "+1@example.com"),
        ],
    )
    def test_the_mailbox_of_an_address(self, rate_limit, address, mailbox):
        assert rate_limit.mailbox_of(address) == mailbox

    def test_the_notice_after_a_change(self, rate_limit, clock):
        stranger, owner = uuid4(), uuid4()

        def notices(account_id, *addresses):
            return [rate_limit.change_notice_quota_ok(account_id, address) for address in addresses]

        assert notices(stranger, OLD, OLD.upper(), OLD, OLD) == [True, True, True, False]  # three an hour
        # Five a day of one account, whatever address it leaves
        assert notices(stranger, *(f"victim+{number}@example.com" for number in range(3))) == [True, True, False]
        # The notice to the owner of an account somebody has taken over: another spelling of the address
        # is another count
        assert notices(owner, "victim@example.com") == [True]

    def test_a_notice_that_cannot_be_counted_goes_out(self, rate_limit, monkeypatch, caplog):
        def broken():
            raise RuntimeError("redis://user:s3cret@redis")

        monkeypatch.setattr(rate_limit, "_budget_counter", broken)

        assert rate_limit.change_notice_quota_ok(uuid4(), OLD) is True
        assert rate_limit.confirmation_mail_quota_ok(uuid4(), OLD) is False
        rate_limit.take_back_confirmation_mail(uuid4(), OLD)
        assert "RuntimeError" in caplog.text and "s3cret" not in caplog.text

    def test_the_counter_does_not_name_the_address(self, rate_limit, monkeypatch):
        storage, account_id = rate_limit.limiter.limiter.storage, uuid4()
        rate_limit.confirmation_mail_quota_ok(account_id, OLD)
        keys = list(storage.events)

        assert len(keys) == 5  # the hour and the day of the two, the mailbox, the account, all
        for key in keys:
            assert OLD.split("@")[0] not in key
            assert hashlib.sha256(OLD.encode()).hexdigest()[:32] not in key
        # Keyed: with another secret the same address is counted under other keys.
        monkeypatch.setattr(rate_limit, "settings", SimpleNamespace(JWT_SECRET_KEY="another-secret"))
        rate_limit.confirmation_mail_quota_ok(account_id, OLD)
        assert len(storage.events) == 5 + 3

    def test_a_reminder_a_week_for_each_account(self, rate_limit, clock):
        first, second = uuid4(), uuid4()

        def due(account_id):
            return rate_limit.confirmation_reminder_ok(account_id)

        assert [due(first), due(first), due(second)] == [True, False, True]
        clock.now = T0 + 7 * DAY - 1
        assert due(first) is False
        clock.now = T0 + 7 * DAY + 1
        assert [due(first), due(first)] == [True, False]
        rate_limit.take_back_confirmation_reminder(first)
        assert [due(first), due(first), due(second)] == [True, False, True]

    def test_reminders_that_never_leave_are_tried_ten_times_a_day(self, rate_limit, clock):
        """Nobody asks for one, so no visitor's limit holds for them."""
        account_id = uuid4()

        def due():
            allowed = rate_limit.confirmation_reminder_ok(account_id)
            if allowed:
                rate_limit.take_back_confirmation_reminder(account_id)
            return allowed

        assert [due() for _ in range(12)] == [True] * 10 + [False] * 2
        clock.now = T0 + DAY + 1
        assert due() is True

    def test_no_reminder_when_the_counter_fails(self, rate_limit, monkeypatch, caplog):
        def broken(*_args, **_kwargs):
            raise ConnectionError("redis://:password@redis.internal is down")

        for name in ("acquire_entry", "clear"):
            monkeypatch.setattr(rate_limit.limiter.limiter.storage, name, broken)

        assert rate_limit.confirmation_reminder_ok(uuid4()) is False
        rate_limit.take_back_confirmation_reminder(uuid4())  # raises nothing

        assert caplog.text.count("ConnectionError") == 2
        assert "redis.internal" not in caplog.text


# ---------------------------------------------------------------------------
# Alert e-mails
# ---------------------------------------------------------------------------


class TestAlerts:
    """notifications.dispatch_alert, with SendGrid as the only stand-in."""

    @pytest_asyncio.fixture
    async def one_more_alert(self, everything, merchant, db, session_factory, monkeypatch):
        """`await one_more_alert()`: the merchant gets an alert, in the app and by e-mail. What became of it."""
        tasks = importlib.import_module("workers.tasks.notification_tasks")
        monkeypatch.setattr(tasks, "_get_task_session_maker", lambda: session_factory)
        alerts = importlib.import_module("models.alert")
        kind = alerts.AlertType.COMPETITOR_PRICE_CHANGE
        configuration = alerts.AlertConfiguration(
            user_id=merchant.id,
            name="Prices",
            alert_type=kind,
            channels=[alerts.AlertChannel.IN_APP, alerts.AlertChannel.EMAIL],
        )
        db.add(configuration)
        await db.commit()

        async def dispatch():
            alert = alerts.Alert(
                user_id=merchant.id,
                configuration_id=configuration.id,
                alert_type=kind,
                title=f"Price change: {PRODUCT}",
                message=f"{PRODUCT} cost less",
                data={"product_name": PRODUCT},
                created_at=datetime.now(UTC),
            )
            db.add(alert)
            await db.commit()
            return await tasks._dispatch_alert_async(alert.id)

        return dispatch

    async def test_the_first_one_held_back_sends_the_link(self, site, one_more_alert, outbox):
        for _ in range(2):
            result = await one_more_alert()
            assert (result["channels_sent"], result["channels_failed"]) == (["in_app"], ["email"])
            assert result["errors"] == {"email": NOT_CONFIRMED}
        assert outbox.sent == [(CONFIRMATION_CATEGORY, OLD)]
        assert PRODUCT not in json.dumps(outbox.messages)

        assert await confirm(site, token_in(outbox.messages[0])) == CONFIRMED

        assert (await one_more_alert())["channels_sent"] == ["in_app", "email"]
        assert outbox.sent[1:] == [(ALERT_CATEGORY, OLD)]
        assert PRODUCT in json.dumps(outbox.messages[1])

    async def test_a_reminder_a_week(self, one_more_alert, outbox, clock):
        for days, sent in ((0, 1), (6, 1), (8, 2), (9, 2)):
            clock.now = T0 + days * DAY
            await one_more_alert()
            assert outbox.sent == [(CONFIRMATION_CATEGORY, OLD)] * sent, f"after {days} days"

    @pytest.mark.parametrize("failure", [refused, no_connection])
    async def test_one_that_never_left_is_tried_again_with_the_next_alert(self, one_more_alert, outbox, failure):
        good, outbox.answer = outbox.answer, failure
        assert (await one_more_alert())["errors"] == {"email": NOT_CONFIRMED}
        outbox.answer = good

        await one_more_alert()
        await one_more_alert()

        assert len(outbox.messages) == 2

    async def test_sendgrid_is_not_asked_without_end_about_an_address_it_refuses(self, one_more_alert, outbox):
        outbox.answer = refused

        for _ in range(12):
            assert (await one_more_alert())["errors"] == {"email": NOT_CONFIRMED}

        assert len(outbox.messages) == 10

    async def test_and_so_is_one_over_the_limit_of_its_address(self, one_more_alert, merchant, outbox, clock):
        rate_limit = importlib.import_module("core.rate_limit")
        assert all(rate_limit.confirmation_mail_quota_ok(merchant.id, OLD) for _ in range(3))
        assert (await one_more_alert())["errors"] == {"email": NOT_CONFIRMED}
        assert outbox.sent == []
        clock.now = T0 + HOUR + 1

        await one_more_alert()
        await one_more_alert()

        assert outbox.sent == [(CONFIRMATION_CATEGORY, OLD)]

    async def test_one_without_an_answer_is_not(self, one_more_alert, outbox):
        """It may have gone out: a second one could be the second in a week."""
        good, outbox.answer = outbox.answer, timed_out
        assert (await one_more_alert())["errors"] == {"email": NOT_CONFIRMED}
        outbox.answer = good

        await one_more_alert()

        assert len(outbox.messages) == 1

    async def test_the_reason_stays_when_no_email_can_be_sent(self, one_more_alert, no_email):
        result = await one_more_alert()

        assert (result["channels_sent"], result["errors"]) == (["in_app"], {"email": NOT_CONFIRMED})

    async def test_no_transaction_is_open_while_sendgrid_answers(
        self, site, one_more_alert, merchant, confirmation, outbox, held
    ):
        """A merchant who acknowledges the alert at that moment would wait for its row as long."""
        await one_more_alert()
        await confirm(site, confirmation.create_confirmation_token(merchant.id, OLD))
        await one_more_alert()

        assert outbox.sent == [(CONFIRMATION_CATEGORY, OLD), (ALERT_CATEGORY, OLD)]
        assert held == [0, 0]
