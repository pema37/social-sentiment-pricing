"""
Wrong passwords are counted per account, whatever address they come from (BUG-728).

The sign-in had one limit, five requests a minute per visitor's address: somebody with many addresses
could go on guessing one merchant's password. Now an account takes ten wrong ones in 15 minutes from one
client, and 25 from all the clients together that it does not know. A browser or a network that has
signed in to it before does not feel the second count (core/password_attempts.py): so strangers do not
lock the merchant out, and "forgot password" lets them in on a new device.

The real routes (auth, users) with a real AsyncSession on SQLite and the real limiter, in memory. Every
request comes from the address its X-Real-IP names, as behind Railway's edge. bcrypt is replaced:
it takes a quarter of a second for each password, and here it is only asked which ones it saw.
"""

import asyncio
import importlib
import logging
import re
from datetime import UTC, datetime, timedelta
from itertools import count
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from slowapi.errors import RateLimitExceeded

_REAL_ASYNC_CLIENT = httpx.AsyncClient  # kept before any test replaces it (see conftest.network)

pytestmark = pytest.mark.timeout(300)  # the first test imports the application's modules

BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL
FRONTEND = "https://app.actualprice.test"  # conftest.FRONTEND_URL
LOGIN = "/api/v1/auth/login"
FORM_LOGIN = "/api/v1/auth/login/oauth"
LOGOUT = "/api/v1/auth/logout"
RESET = "/api/v1/auth/reset-password"
CHANGE_PASSWORD = "/api/v1/users/me/change-password"

MERCHANT = "merchant@example.com"
NOBODY = "nobody@example.com"
OTHER = "other@example.com"
PASSWORD, NEW_PASSWORD = "the-merchants-own", "the-merchants-new-one"

HOME, ELSEWHERE, ANYWHERE = "198.51.100.23", "192.0.2.77", "192.0.2.88"
INCORRECT = "Incorrect email or password"
WAIT = "Too many wrong passwords for this email address. Try again in 15 minutes"
TOO_MANY = f"{WAIT}, or reset your password and open the emailed link on this device."
COOKIE = "ssp_browser"
QUARTER, DAY = 15 * 60, 24 * 60 * 60


class Clock:
    """time.time() for the counts: it stands still until a test moves it (as in test_ai_budgets.py)."""

    def __init__(self):
        self.now = 1_000_000_000.0

    def time(self) -> float:
        return self.now


@pytest.fixture(scope="module")
def modules(real_application_modules):
    names = {"auth": "api.v1.routes.auth", "users": "api.v1.routes.users", "attempts": "core.password_attempts"}
    names |= {"rate_limit": "core.rate_limit", "security": "core.security"}
    return SimpleNamespace(**{short: importlib.import_module(name) for short, name in names.items()})


@pytest.fixture
def clock(modules, monkeypatch):
    memory = importlib.import_module("limits.storage.memory")
    storage = modules.rate_limit.limiter.limiter.storage
    assert isinstance(storage, memory.MemoryStorage)  # these tests run without Redis
    stand_in = Clock()
    with monkeypatch.context() as patched:
        patched.setattr(memory, "time", stand_in)
        patched.setattr(modules.attempts, "time", stand_in)
        yield stand_in
        storage.timer.join()  # a thread that reads the same clock
        modules.rate_limit.limiter.reset()


@pytest.fixture
def looked_at(modules, monkeypatch) -> list[str]:
    """The passwords that were compared with an account's. The "hash" of a password is the password."""
    seen: list[str] = []

    def verify(password: str, stored: str) -> bool:
        seen.append(password)
        return password == stored

    for routes in (modules.auth, modules.users):
        monkeypatch.setattr(routes, "verify_password", verify)
        monkeypatch.setattr(routes, "hash_password", lambda password: password)
    return seen


@pytest_asyncio.fixture
async def site(modules, session_factory, settings, clock, looked_at, monkeypatch):
    """
    `await site(path, address, body)`: the answer to a request from that address, by a browser of its
    own, or by `browser`, the jar in which one keeps its cookies.
    """

    class Marks:  # Redis, where a new password ends the account's sessions
        async def set(self, name, value, ex=None):
            return True

    monkeypatch.setattr(importlib.import_module("core.token_revocation"), "_get_client", Marks)
    monkeypatch.setattr(modules.auth, "reset_mail_available", lambda: True)
    monkeypatch.setattr(settings, "CORS_ORIGINS", FRONTEND)
    limiter = modules.rate_limit.limiter
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, modules.rate_limit.rate_limit_exceeded_handler)
    handlers = importlib.import_module("core.exception_handlers")
    app.add_exception_handler(HTTPException, handlers.http_exception_handler)
    app.include_router(modules.auth.router, prefix="/api/v1")
    app.include_router(modules.users.router, prefix="/api/v1")

    async def _get_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[modules.auth.get_session] = _get_session

    async def send(path, address, body=None, browser=None, **headers):
        async with _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url=BACKEND,
            headers={"Origin": FRONTEND, "X-Real-IP": address, **headers},
            cookies=browser,
        ) as client:
            what = {"data": body} if path == FORM_LOGIN else {"json": body}
            answer = await client.post(path, **what)
            if browser is not None:
                browser.clear()
                browser.update(client.cookies)
            return answer

    limiter.reset()
    yield send
    limiter.reset()


@pytest.fixture
def sign_in(site):
    async def send(address, password=PASSWORD, email=MERCHANT, path=LOGIN, browser=None):
        name = "username" if path == FORM_LOGIN else "email"
        return await site(path, address, {name: email, "password": password}, browser)

    return send


@pytest.fixture
def strangers():
    """Addresses that nobody used before: each request of somebody who has many."""
    return (f"203.0.{third}.{fourth}" for third in count(113) for fourth in range(1, 255))


@pytest.fixture
def guesses(sign_in, strangers):
    """`await guesses(n)`: n wrong passwords for the merchant, each from another address."""

    async def send(times, email=MERCHANT, path=LOGIN):
        return [await sign_in(next(strangers), f"guess {number}", email, path) for number in range(times)]

    return send


@pytest.fixture
def tries(sign_in, clock):
    """`await tries(n, address)`: n wrong passwords from one address, no more than it may send in a minute."""

    async def send(times, address, wrong="mine", **more):
        answers = []
        for number in range(times):
            clock.now += 0 if number % 5 else 61
            answers.append(await sign_in(address, f"{wrong} {number}", **more))
        return answers

    return send


@pytest_asyncio.fixture
async def account(db, tables):
    """`await account(email, password)`: the id of a new account, whose last change was a month ago."""

    async def store(email, password=PASSWORD, **values):
        user = tables.User(
            email=email, hashed_password=password, updated_at=datetime.now(UTC) - timedelta(days=30), **values
        )
        db.add(user)
        await db.commit()
        return user.id

    return store


@pytest_asyncio.fixture
async def merchant(account):
    return await account(MERCHANT)


@pytest.fixture
def reset(site, modules, merchant):
    """`await reset(address)`: the merchant sets a new password with a link from a reset e-mail."""

    async def send(address, browser=None):
        token = modules.security.create_reset_token(str(merchant))
        answer = await site(RESET, address, {"token": token, "new_password": NEW_PASSWORD}, browser)
        assert answer.status_code == 200, answer.text
        return answer

    return send


def statuses(answers) -> list[int]:
    return [answer.status_code for answer in answers]


def told(answer) -> tuple:
    """What an answer says, without what is another in each: the request's id, the date."""
    body = {name: value for name, value in answer.json().items() if name != "correlation_id"}
    headers = {name: value for name, value in answer.headers.items() if name not in ("date", "content-length")}
    return answer.status_code, body, headers


@pytest.mark.usefixtures("merchant")
class TestGuessingOneAccount:
    async def test_an_account_takes_25_wrong_passwords_from_strangers_whatever_their_addresses(
        self, guesses, looked_at
    ):
        answers = await guesses(27)

        assert statuses(answers) == [401] * 25 + [429] * 2
        assert answers[24].json()["detail"] == INCORRECT
        assert answers[25].json()["detail"] == TOO_MANY
        assert answers[25].headers["Retry-After"] == str(QUARTER)
        assert len(looked_at) == 25

    async def test_nor_is_the_right_password_looked_at_then(self, guesses, sign_in, looked_at):
        await guesses(25)

        assert (await sign_in(ELSEWHERE)).status_code == 429
        assert PASSWORD not in looked_at

    async def test_and_ten_from_one_of_them(self, tries, sign_in, looked_at):
        """One network alone cannot use up the count of all: a script with an old password, say."""
        answers = await tries(12, ANYWHERE)

        assert statuses(answers) == [401] * 10 + [429] * 2
        assert answers[10].json()["detail"].startswith("Too many wrong passwords for this email address. Try again in")
        assert len(looked_at) == 10
        assert (await sign_in(ELSEWHERE)).status_code == 200

    async def test_nor_can_one_network_with_both_ways_to_sign_in(self, tries, sign_in):
        """The two have a limit of their own per visitor, but share this one: ten in all."""
        answers = await tries(6, ANYWHERE) + await tries(6, ANYWHERE, path=FORM_LOGIN)

        assert statuses(answers) == [401] * 10 + [429] * 2
        assert (await sign_in(ELSEWHERE)).status_code == 200

    @pytest.mark.parametrize("path", [LOGIN, FORM_LOGIN])
    async def test_both_ways_to_sign_in_share_the_count_of_the_strangers(self, guesses, path):
        assert statuses(await guesses(12, path=LOGIN) + await guesses(13, path=FORM_LOGIN)) == [401] * 25

        (answer,) = await guesses(1, path=path)

        assert (answer.status_code, answer.json()["detail"]) == (429, TOO_MANY)

    async def test_an_address_without_an_account_answers_the_same(self, guesses):
        for path in (LOGIN, FORM_LOGIN):
            with_account, without = await guesses(14, MERCHANT, path), await guesses(14, NOBODY, path)
            assert [told(answer) for answer in with_account] == [told(answer) for answer in without]
        assert with_account[-1].status_code == 429

    async def test_another_spelling_is_the_same_account(self, guesses):
        for spelling in ("Merchant@example.com", "MERCHANT@EXAMPLE.COM"):
            assert statuses(await guesses(12, spelling)) == [401] * 12

        assert statuses(await guesses(2)) == [401, 429]

    @pytest.mark.parametrize("path", [LOGIN, FORM_LOGIN])
    async def test_requests_sent_at_once_cannot_pass_together(self, sign_in, strangers, looked_at, path):
        answers = await asyncio.gather(
            *(sign_in(next(strangers), f"guess {number}", path=path) for number in range(40))
        )

        assert sorted(statuses(answers)) == [401] * 25 + [429] * 15
        assert len(looked_at) == 25

    async def test_only_wrong_passwords_count(self, sign_in, strangers, guesses, account):
        await account(OTHER, is_active=False)

        assert statuses([await sign_in(next(strangers)) for _ in range(26)]) == [200] * 26
        assert statuses([await sign_in(next(strangers), email=OTHER) for _ in range(26)]) == [403] * 26
        assert statuses(await guesses(26)) == [401] * 25 + [429]

    async def test_a_count_is_over_a_quarter_of_an_hour_after_its_first_wrong_password(self, guesses, sign_in, clock):
        await guesses(1)
        clock.now += 60
        await guesses(24)
        assert statuses(await guesses(1)) == [429]

        clock.now += QUARTER - 61
        (refused,) = await guesses(1)
        assert (refused.status_code, refused.headers["Retry-After"]) == (429, "1")
        assert "Try again in 1 minute, " in refused.json()["detail"]
        clock.now += 1.5
        assert (await sign_in(ELSEWHERE)).status_code == 200
        assert statuses(await guesses(26)) == [401] * 25 + [429]

    async def test_the_wait_is_that_of_the_count_that_ends_last(self, guesses, tries):
        await guesses(15)

        refused = (await tries(11, ANYWHERE))[10]  # its own ten began 61 seconds after the strangers' 25

        assert refused.status_code == 429
        assert refused.headers["Retry-After"] == str(QUARTER - 2 * 61)

    async def test_the_guesses_for_one_account_hold_up_no_other(self, guesses, account, sign_in):
        await account(OTHER)

        await guesses(26)
        await guesses(26, NOBODY)

        assert (await sign_in(ELSEWHERE, email=OTHER)).status_code == 200
        assert statuses(await guesses(1, "no-one@example.com")) == [401], "nor another address without one"

    async def test_the_refusal_names_no_reset_when_no_email_can_be_sent(self, guesses, modules, monkeypatch):
        monkeypatch.setattr(modules.auth, "reset_mail_available", lambda: False)

        assert (await guesses(26))[25].json()["detail"] == f"{WAIT}."


@pytest.mark.usefixtures("merchant")
class TestTheMerchantGetsIn:
    """While strangers use up their count."""

    async def test_on_a_browser_that_has_signed_in_before_from_any_address(self, sign_in, guesses):
        browser = httpx.Cookies()
        await sign_in(HOME, browser=browser)
        await guesses(26)

        assert (await sign_in(ELSEWHERE)).status_code == 429, "a new one"
        assert (await sign_in(ELSEWHERE, browser=browser)).status_code == 200

    @pytest.mark.parametrize(("before", "now"), [(HOME, HOME), ("2001:db8:1:2::7", "2001:db8:1:2:abcd::9")])
    async def test_from_a_network_that_has_signed_in_before_without_a_cookie(self, sign_in, guesses, before, now):
        """Safari keeps no cookie of another site, which the API is to the frontend; a script has none."""
        await sign_in(before)
        await guesses(26)

        assert (await sign_in(now)).status_code == 200
        assert (await sign_in("2001:db8:1:3::7")).status_code == 429, "another network"

    async def test_on_a_new_device_after_a_password_reset(self, sign_in, guesses, reset):
        await guesses(26)
        assert (await sign_in(ELSEWHERE)).status_code == 429

        await reset(ELSEWHERE)
        assert statuses(await guesses(26)) == [401] * 25 + [429], "the strangers go on"

        assert (await sign_in(ELSEWHERE, NEW_PASSWORD)).status_code == 200

    async def test_on_any_device_after_a_reset_when_they_were_the_one_who_forgot_it(self, sign_in, tries, reset):
        """Ten wrong ones, on the usual browser or on a new one: a new password forgets them all."""
        usual = httpx.Cookies()
        await sign_in(HOME, browser=usual)
        assert statuses(await tries(11, HOME, browser=usual) + await tries(11, ELSEWHERE)) == [*[401] * 10, 429] * 2

        await reset(ANYWHERE)  # the link opened on the phone

        assert (await sign_in(HOME, NEW_PASSWORD, browser=usual)).status_code == 200
        assert (await sign_in(ELSEWHERE, NEW_PASSWORD)).status_code == 200

    async def test_after_changing_the_password_in_the_settings(self, site, sign_in, guesses, modules, merchant):
        token = modules.security.create_access_token({"sub": str(merchant), "role": "USER"})
        browser = httpx.Cookies()
        body = {"current_password": PASSWORD, "new_password": NEW_PASSWORD}
        changed = await site(CHANGE_PASSWORD, HOME, body, browser, Authorization=f"Bearer {token}")
        assert changed.status_code == 200, changed.text
        await guesses(26)

        assert (await sign_in(ANYWHERE, NEW_PASSWORD)).status_code == 429, "a new one"
        assert (await sign_in(ELSEWHERE, NEW_PASSWORD, browser=browser)).status_code == 200, "by its browser"
        assert (await sign_in(HOME, NEW_PASSWORD)).status_code == 200, "by its network"

    async def test_with_a_new_email_address(self, sign_in, guesses, db, tables, merchant):
        browser = httpx.Cookies()
        await sign_in(HOME, browser=browser)
        user = await db.get(tables.User, merchant)
        user.email = OTHER
        await db.commit()
        await guesses(26, OTHER)

        assert (await sign_in(ELSEWHERE, email=OTHER, browser=browser)).status_code == 200


@pytest.mark.usefixtures("merchant")
class TestWhoIsKnown:
    async def test_a_known_browser_has_ten_wrong_passwords_of_its_own(self, sign_in, strangers, guesses):
        browser, another = httpx.Cookies(), httpx.Cookies()
        await sign_in(HOME, browser=browser)
        await sign_in(HOME, browser=another)

        own = [await sign_in(next(strangers), f"stolen {number}", browser=browser) for number in range(10)]
        assert statuses(own) == [401] * 10
        assert (await sign_in(HOME, browser=browser)).status_code == 429, "not even from the known network"
        assert (await sign_in(HOME)).status_code == 200, "which has a count of its own"
        assert (await sign_in(HOME, browser=another)).status_code == 200, "and so has another browser"
        assert statuses(await guesses(26)) == [401] * 25 + [429], "and so have the strangers"

    async def test_a_known_network_has_ten_wrong_passwords_of_its_own(self, sign_in, tries, guesses):
        await sign_in(HOME)

        assert statuses(await tries(11, HOME)) == [401] * 10 + [429]
        assert statuses(await guesses(26)) == [401] * 25 + [429]

    async def test_whoever_knew_the_old_password_is_a_stranger_after_a_new_one(self, sign_in, guesses, reset):
        thief = httpx.Cookies()
        assert (await sign_in(ELSEWHERE, browser=thief)).status_code == 200
        await reset(HOME)
        await guesses(25)

        assert (await sign_in(ELSEWHERE, "guess")).status_code == 429, "its network"
        assert (await sign_in(ANYWHERE, "guess", browser=thief)).status_code == 429, "its browser"

    async def test_an_account_of_their_own_opens_no_other(self, sign_in, guesses, account):
        """The browser and the network of a stranger are known to the stranger's account only."""
        await account(OTHER, "secret")
        browser = httpx.Cookies()
        assert (await sign_in(ELSEWHERE, "secret", OTHER, browser=browser)).status_code == 200
        await guesses(25)

        assert (await sign_in(ELSEWHERE, "guess", browser=browser)).status_code == 429

    @pytest.mark.parametrize(
        "change", ["another id", "another signature", "another secret", "no signature", "no id", "not ascii"]
    )
    async def test_a_made_up_cookie_opens_nothing(
        self, site, sign_in, guesses, modules, merchant, settings, monkeypatch, change
    ):
        browser = httpx.Cookies()
        await sign_in(HOME, browser=browser)
        browser_id, signature = browser[COOKIE].split(".")
        with monkeypatch.context() as patched:
            patched.setattr(settings, "JWT_SECRET_KEY", "a secret that is not the API's own")
            user = SimpleNamespace(id=merchant, email=MERCHANT, hashed_password=PASSWORD)
            forged = modules.attempts.browser_cookie(user)
        made_up = {
            "another id": f"{browser_id[:-1]}{'A' if browser_id[-1] != 'A' else 'B'}.{signature}",
            "another signature": f"{browser_id}.{'0' * len(signature)}",
            "another secret": forged,
            "no signature": browser_id,
            "no id": f".{signature}",
            "not ascii": f"{browser_id}.\u00e9",
        }[change]
        await guesses(25)

        headers = {"Cookie": f"{COOKIE}={made_up}".encode("latin-1")}
        answer = await site(LOGIN, ELSEWHERE, {"email": MERCHANT, "password": "guess"}, **headers)

        assert answer.status_code == 429

    async def test_nobody_is_known_at_the_form(self, sign_in, tries, guesses, clock):
        """Any site can submit it, and would use up the count of a visitor, or see whose visitor it is."""
        browser = httpx.Cookies()
        await sign_in(HOME, browser=browser)
        await sign_in(HOME, path=FORM_LOGIN, browser=browser)

        planted = await tries(11, HOME, "planted", path=FORM_LOGIN, browser=browser)
        assert statuses(planted) == [401] * 10 + [429]
        assert (await sign_in(HOME)).status_code == 200, "the known network's own count was not touched"
        assert (await sign_in(HOME, browser=browser)).status_code == 200, "nor was the browser's"

        clock.now += QUARTER
        await guesses(25)
        assert (await sign_in(HOME, path=FORM_LOGIN, browser=browser)).status_code == 429, "a stranger there"
        assert (await sign_in(HOME, browser=browser)).status_code == 200

    async def test_a_network_is_forgotten_a_month_after_the_last_sign_in(self, sign_in, guesses, clock):
        await sign_in(HOME)
        clock.now += 29 * DAY
        assert (await sign_in(HOME)).status_code == 200
        clock.now += 29 * DAY
        await guesses(25)
        assert (await sign_in(HOME)).status_code == 200, "its last sign-in was 29 days ago"

        clock.now += 31 * DAY
        await guesses(25)
        assert (await sign_in(HOME)).status_code == 429, "its last sign-in was 31 days ago"

    async def test_an_account_gets_to_know_ten_networks_a_day(self, sign_in, strangers, guesses, clock):
        """Each is a key in Redis for a month, and an account of their own is all somebody needs to add one."""
        networks = [next(strangers) for _ in range(11)]
        assert statuses([await sign_in(network) for network in networks]) == [200] * 11
        await guesses(25)
        assert statuses([await sign_in(network) for network in networks]) == [200] * 10 + [429]

        clock.now += DAY
        assert (await sign_in(networks[10])).status_code == 200
        await guesses(25)
        assert (await sign_in(networks[10])).status_code == 200

    async def test_and_the_one_a_reset_comes_from_whatever_the_day_was_like(self, sign_in, strangers, guesses, reset):
        """Ten networks of a thief, or of a phone on its way: the refusal promises that a reset helps."""
        assert statuses([await sign_in(next(strangers)) for _ in range(10)]) == [200] * 10

        await reset(ELSEWHERE)
        assert (await sign_in(HOME, NEW_PASSWORD)).status_code == 200
        await guesses(26)

        assert (await sign_in(ELSEWHERE, NEW_PASSWORD)).status_code == 200
        assert (await sign_in(HOME, NEW_PASSWORD)).status_code == 429, "a new password brings no ten new ones"

    async def test_signing_in_again_uses_up_none_of_the_ten(self, sign_in, guesses, clock):
        for _ in range(11):
            clock.now += 61
            assert (await sign_in(HOME)).status_code == 200
        await sign_in(ELSEWHERE)
        await guesses(25)

        assert (await sign_in(ELSEWHERE)).status_code == 200


@pytest.mark.usefixtures("merchant")
class TestTheBrowsersCookie:
    def cookie_of(self, answer) -> str | None:
        return next((line for line in answer.headers.get_list("set-cookie") if line.startswith(f"{COOKIE}=")), None)

    async def test_a_sign_in_sets_it(self, sign_in):
        browser = httpx.Cookies()
        values = []
        for _ in range(2):
            value, *attributes = self.cookie_of(await sign_in(HOME, browser=browser)).split("; ")
            assert re.fullmatch(COOKIE + r"=[A-Za-z0-9_-]{22}\.[0-9a-f]{32}", value)
            assert set(attributes) == {"HttpOnly", "Secure", "SameSite=none", f"Path={LOGIN}", "Max-Age=15552000"}
            values.append(value)

        assert values[0] != values[1], "a new one each time"

    async def test_nothing_else_sets_it(self, sign_in, account, reset):
        await account("closed@example.com", is_active=False)

        answers = [
            await sign_in(HOME, "wrong"),
            await sign_in(HOME, email="closed@example.com"),
            await sign_in(HOME, path=FORM_LOGIN),
            await reset(HOME),
        ]

        assert [(answer.status_code, self.cookie_of(answer)) for answer in answers] == [
            (401, None),
            (403, None),
            (200, None),
            (200, None),
        ]

    async def test_it_outlives_sign_out(self, site, sign_in):
        browser = httpx.Cookies()
        await sign_in(HOME, browser=browser)
        before = browser[COOKIE]

        await site(LOGOUT, HOME, browser=browser)

        assert browser[COOKIE] == before and "ssp_access_token" not in browser


class TestWhatIsKept:
    async def test_no_address_and_no_browser_can_be_read_from_the_storage(self, sign_in, guesses, merchant, modules):
        browser = httpx.Cookies()
        await sign_in(HOME, browser=browser)
        await sign_in(ELSEWHERE, "wrong", browser=browser)
        await guesses(1)
        await guesses(1, NOBODY)

        storage = modules.rate_limit.limiter.limiter.storage
        wrong, known = ([key for key in storage.storage if name in key] for name in ("wrong-password", "known-network"))
        assert (len(wrong), len(known)) == (5, 2)
        for key in [*wrong, *known]:
            assert re.search(rf"/([0-9a-f]{{32}}|{merchant})(/|$)", key), key
            texts = (MERCHANT, NOBODY, "example.com", HOME, ELSEWHERE, "203.0.113.", *browser[COOKIE].split("."))
            assert not any(text in key for text in texts), key

    async def test_the_log_names_the_account_once_and_nothing_else(self, guesses, merchant, modules, caplog):
        with caplog.at_level(logging.DEBUG):
            await guesses(27)
            await guesses(27, NOBODY)

        lines = [record.getMessage() for record in caplog.records if record.name == modules.attempts.__name__]
        ours = [
            record.getMessage() for record in caplog.records if record.name.split(".")[0] not in ("aiosqlite", "httpx")
        ]
        assert lines == [f"Too many wrong passwords for user {merchant}: sign-ins are refused for a while"]
        assert not any(text in line for line in ours for text in (MERCHANT, NOBODY, "203.0.113."))


@pytest.mark.usefixtures("merchant")
class TestWithoutTheCount:
    async def test_a_storage_that_raises_locks_nobody_out(self, sign_in, guesses, modules, monkeypatch, caplog):
        class Broken:
            def __getattr__(self, name):
                raise RuntimeError("redis://:secret@host")

        monkeypatch.setattr(modules.attempts, "limiter", SimpleNamespace(enabled=True, limiter=Broken()))

        assert statuses(await guesses(26)) == [401] * 26
        assert (await sign_in(ELSEWHERE)).status_code == 200
        assert "could not be counted per account (RuntimeError)" in caplog.text and "secret" not in caplog.text

    async def test_nothing_is_counted_while_the_limiter_is_switched_off(self, guesses, modules, monkeypatch):
        monkeypatch.setattr(modules.rate_limit.limiter, "enabled", False)

        assert statuses(await guesses(26)) == [401] * 26
