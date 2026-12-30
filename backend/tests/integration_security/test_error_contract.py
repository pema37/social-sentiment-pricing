"""
The error answers of the production application carry `detail`, the key the frontend reads.

main.py has core.exception_handlers.http_exception_handler answer every HTTPException.
Until 2026-12-11 its body was {"error", "status_code", "correlation_id"}, while the
frontend's parseErrorMessage (lib/api/client.ts) reads `detail` (then `message`) and
otherwise shows a text chosen by the status code. So in production a wrong password at
sign-in read "Your session has expired. Please log in again.", an address that already
had an account "Invalid request. Please check your input.", a deactivated account
"Access denied.", and every other message of the API was replaced the same way. The
handler also left out the exception's headers (WWW-Authenticate on a 401).

Now the body carries `detail` as well, the same value as `error`, and the exception's
headers are sent. The other error answers keep their shape: a request that fails
validation gets FastAPI's list of errors under `detail`, an unknown path
{"detail": "Not Found"}, the rate limit {"detail": ...} (core/rate_limit.py).

POST /auth/refresh answers every refused refresh token with that same body (built by the
same handler) and deletes the session cookies (test_login_csrf.py has the cookie details).

The application is main.py's, built from the real modules (conftest.py), its database
replaced by SQLite. Nothing is sent over the network.
"""

import asyncio
import importlib
import logging
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
import structlog
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

# The first test pays for importing the whole application.
pytestmark = pytest.mark.timeout(300)

BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL

LOGIN = "/api/v1/auth/login"
REGISTER = "/api/v1/auth/register"
REFRESH = "/api/v1/auth/refresh"
ME = "/api/v1/auth/me"

PASSWORD = "Correct-Horse-7"
SESSION_COOKIES = {"ssp_access_token", "ssp_refresh_token"}


# ---------------------------------------------------------------------------
# The application
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def production(real_application_modules):
    """
    main.py's application. Importing main.py configures logging (the root logger's
    handlers and level, structlog) and Sentry: the root logger is put back at once,
    structlog when this file is done, and Sentry is not started (as tests/test_api_health.py
    does).
    """
    root_logger = logging.getLogger()
    handlers, level = list(root_logger.handlers), root_logger.level
    structlog_config = structlog.get_config() if structlog.is_configured() else None
    try:
        try:
            with patch("sentry_sdk.init"):
                main = importlib.import_module("main")
        finally:
            root_logger.handlers[:] = handlers
            root_logger.setLevel(level)
        yield main.app
    finally:
        if structlog_config is None:
            structlog.reset_defaults()
        else:
            structlog.configure(**structlog_config)


@pytest.fixture(scope="module")
def password_hash(real_application_modules):
    """One bcrypt hash for every account here: hashing takes a quarter of a second."""
    return importlib.import_module("core.security").hash_password(PASSWORD)


@pytest_asyncio.fixture
async def api(production, session_factory):
    """A client of main.py's application, on a fresh SQLite database, with an empty rate limit."""
    get_session = importlib.import_module("db.session").get_session

    async def _get_session():
        async with session_factory() as session:
            yield session

    production.dependency_overrides[get_session] = _get_session
    limiter = importlib.import_module("core.rate_limit").limiter
    limiter.reset()
    client = _REAL_ASYNC_CLIENT(
        transport=httpx.ASGITransport(app=production, raise_app_exceptions=False), base_url=BACKEND
    )
    try:
        yield client
    finally:
        await client.aclose()
        production.dependency_overrides.clear()
        limiter.reset()


@pytest_asyncio.fixture
async def accounts(db, tables, password_hash):
    """A merchant who can sign in, and a deactivated account with the same password."""

    async def account(name, active=True):
        user = tables.User(email=f"{name}@example.com", hashed_password=password_hash, is_active=active)
        db.add(user)
        await db.commit()
        return SimpleNamespace(id=user.id, email=user.email)

    return SimpleNamespace(merchant=await account("merchant"), deactivated=await account("deactivated", active=False))


def production_error(response, status_code, detail) -> dict:
    """The body main.py gives an HTTPException: `detail` and `error` alike, and the request's correlation id."""
    return {
        "error": detail,
        "detail": detail,
        "status_code": status_code,
        "correlation_id": response.headers["x-correlation-id"],
    }


def set_cookies(response) -> set[str]:
    """The names of the cookies the response sets or deletes."""
    return {header.split("=", 1)[0] for header in response.headers.get_list("set-cookie")}


# ---------------------------------------------------------------------------
# The handler, on routes that raise
# ---------------------------------------------------------------------------


class TestTheHandler:
    """main.py's exception handlers, copied onto an application of a few routes that raise."""

    @pytest_asyncio.fixture
    async def raising(self, production):
        app = FastAPI()
        for exception_class, handler in production.exception_handlers.items():
            app.add_exception_handler(exception_class, handler)

        @app.get("/raise/{status_code}")
        async def raise_it(status_code: int):
            raise HTTPException(status_code=status_code, detail=f"The answer for {status_code}")

        @app.get("/unauthorized")
        async def unauthorized():
            raise HTTPException(
                status_code=401, detail="Could not validate credentials", headers={"WWW-Authenticate": "Bearer"}
            )

        @app.get("/structured")
        async def structured():
            raise HTTPException(status_code=409, detail={"code": "ALREADY_LINKED", "message": "Already linked"})

        client = _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND
        )
        yield client
        await client.aclose()

    @pytest.mark.parametrize("status_code", [400, 401, 403, 404, 409, 422, 429, 500, 502, 503])
    async def test_the_body_carries_detail_and_error(self, raising, status_code):
        response = await raising.get(f"/raise/{status_code}")

        body = response.json()
        correlation_id = body.pop("correlation_id")
        assert response.status_code == status_code
        assert body == {
            "error": f"The answer for {status_code}",
            "detail": f"The answer for {status_code}",
            "status_code": status_code,
        }
        assert isinstance(correlation_id, str) and correlation_id

    async def test_the_headers_of_the_exception_are_sent(self, raising):
        """A 401 names its scheme (RFC 9110); the handler used to drop the exception's headers."""
        response = await raising.get("/unauthorized")

        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"
        assert response.json()["detail"] == "Could not validate credentials"

    async def test_a_detail_that_is_not_text_is_sent_as_it_is(self, raising):
        response = await raising.get("/structured")

        body = response.json()
        assert response.status_code == 409
        assert body["detail"] == body["error"] == {"code": "ALREADY_LINKED", "message": "Already linked"}


class TestAnUnexpectedError:
    """
    An error that no route answers, behind main.py's own middlewares (BUG-1124). Starlette calls the
    handler for Exception outside all of them: its 500 had no CORS headers and no X-Correlation-ID, so
    that no browser let the page read it.
    """

    @pytest_asyncio.fixture
    async def failing(self, production):
        """The application, a client's get(), the errors its handler was `told` of, and those `left` to the server."""
        app, told, left, waiting = FastAPI(), [], [], asyncio.Event()
        app.user_middleware = list(production.user_middleware)
        app.state.limiter = production.state.limiter
        for exception_class, handler in production.exception_handlers.items():
            app.add_exception_handler(exception_class, handler)

        async def tell(request, error):
            told.append(error)
            return await production.exception_handlers[Exception](request, error)

        app.add_exception_handler(Exception, tell)

        @app.get("/fine")
        async def fine():
            return {}

        @app.get("/unexpected")
        async def unexpected():
            raise RuntimeError("not expected")

        @app.get("/breaks-off")
        async def breaks_off():
            async def lines():
                yield "the first line"
                raise RuntimeError("not expected")

            return StreamingResponse(lines())

        @app.get("/waits")
        async def waits():
            waiting.set()
            await asyncio.Event().wait()

        async def server(scope, receive, send):
            try:
                await app(scope, receive, send)
            except Exception as error:
                left.append(error)
                raise

        app.state.limiter.reset()
        transport = httpx.ASGITransport(app=server, raise_app_exceptions=False)
        async with _REAL_ASYNC_CLIENT(transport=transport, base_url=BACKEND) as client:
            yield SimpleNamespace(app=app, get=client.get, told=told, left=left, waiting=waiting)
        app.state.limiter.reset()

    async def test_has_the_headers_of_every_other_answer(self, failing):
        origin = importlib.import_module("core.config").settings.cors_origins_list[0]
        headers = {"Origin": origin, "X-Correlation-ID": "support-ticket-4711"}

        usual = await failing.get("/fine", headers=headers)
        response = await failing.get("/unexpected", headers=headers)

        assert response.status_code == 500
        assert response.json() == {"error": "Internal server error", "correlation_id": "support-ticket-4711"}
        assert response.headers["access-control-allow-origin"] == origin
        assert response.headers["access-control-expose-headers"] == "X-Correlation-ID"
        assert response.headers["x-correlation-id"] == "support-ticket-4711"
        usual.headers["content-length"] = response.headers["content-length"]
        assert response.headers == usual.headers
        assert [str(error) for error in failing.told] == ["not expected"]
        assert failing.left == []

    async def test_after_the_answer_has_begun_breaks_it_off(self, failing):
        response = await failing.get("/breaks-off")

        assert (response.status_code, response.text) == (200, "the first line")
        assert [str(error) for error in failing.told] == ["not expected"]
        assert failing.left == failing.told

    async def test_of_a_middleware_outside_is_answered_by_starlette(self, failing):
        @failing.app.middleware("http")
        async def outside(request, call_next):
            await call_next(request)
            raise RuntimeError("not expected")

        response = await failing.get("/fine")

        assert (response.status_code, response.json()["error"]) == (500, "Internal server error")
        assert [str(error) for error in failing.told] == ["not expected"]
        assert failing.left == failing.told

    async def test_is_not_what_a_cancelled_request_is(self, failing):
        request = asyncio.create_task(failing.get("/waits"))
        await failing.waiting.wait()
        request.cancel()

        with pytest.raises(asyncio.CancelledError):
            await request

        assert failing.told == failing.left == []


# ---------------------------------------------------------------------------
# main.py's application
# ---------------------------------------------------------------------------


class TestTheMessagesTheFrontendShows:
    async def test_a_wrong_password(self, api, accounts):
        response = await api.post(LOGIN, json={"email": accounts.merchant.email, "password": "Wrong-Horse-8"})

        assert response.status_code == 401
        assert response.json() == production_error(response, 401, "Incorrect email or password")

    async def test_an_address_that_already_has_an_account(self, api, accounts):
        response = await api.post(
            REGISTER, json={"email": accounts.merchant.email, "password": PASSWORD, "full_name": "Again"}
        )

        assert response.status_code == 400
        assert response.json() == production_error(response, 400, "User already exists")

    async def test_a_deactivated_account(self, api, accounts):
        response = await api.post(LOGIN, json={"email": accounts.deactivated.email, "password": PASSWORD})

        assert response.status_code == 403
        assert response.json() == production_error(response, 403, "User account is deactivated")

    async def test_no_session(self, api):
        response = await api.get(ME)

        assert response.status_code == 401
        assert response.json() == production_error(response, 401, "Could not validate credentials")
        assert response.headers["www-authenticate"] == "Bearer"

    async def test_the_correlation_id_of_the_request_is_kept(self, api):
        response = await api.get(ME, headers={"X-Correlation-ID": "support-ticket-4711"})

        assert response.headers["x-correlation-id"] == "support-ticket-4711"
        assert response.json()["correlation_id"] == "support-ticket-4711"


class TestEveryRefreshFailureAnswersTheSameBody:
    async def test_a_missing_token_and_a_dead_one(self, api):
        """Raised (main.py's handler) or answered by the route itself: one body, so one way to read it."""
        missing = await api.post(REFRESH)
        dead = await api.post(REFRESH, headers={"Cookie": "ssp_access_token=old; ssp_refresh_token=not-a-token"})

        assert missing.status_code == dead.status_code == 401
        assert missing.json() == production_error(missing, 401, "No refresh token provided")
        assert dead.json() == production_error(dead, 401, "Invalid or expired refresh token")
        assert set_cookies(missing) == set()
        assert set_cookies(dead) == SESSION_COOKIES

    async def test_a_deactivated_account(self, api, accounts):
        token = importlib.import_module("core.security").create_refresh_token(
            {"sub": str(accounts.deactivated.id), "role": "USER"}
        )

        response = await api.post(REFRESH, headers={"Cookie": f"ssp_refresh_token={token}"})

        assert response.status_code == 403
        assert response.json() == production_error(response, 403, "User account is deactivated")
        assert set_cookies(response) == SESSION_COOKIES


class TestTheOtherErrorAnswersKeepTheirShape:
    async def test_a_request_that_fails_validation(self, api):
        """FastAPI's list of errors under `detail`: what parseFieldErrors reads."""
        response = await api.post(LOGIN, json={})

        body = response.json()
        assert response.status_code == 422
        assert list(body) == ["detail"]
        assert {tuple(error["loc"]) for error in body["detail"]} == {("body", "email"), ("body", "password")}

    async def test_an_unknown_path(self, api):
        response = await api.get("/api/v1/no-such-route")

        assert (response.status_code, response.json()) == (404, {"detail": "Not Found"})

    async def test_the_rate_limit(self, api):
        answers = [await api.post(REFRESH) for _ in range(6)]

        assert [answer.status_code for answer in answers] == [401] * 5 + [429]
        assert answers[-1].json() == {"detail": "Too many requests. Please try again later."}
