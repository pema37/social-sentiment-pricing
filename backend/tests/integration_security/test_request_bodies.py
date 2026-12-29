"""
What the application reads of a request's body, and what it says about one it refuses (BUG-362).

Until 2026-12-24 nothing bounded a body, and a 422 sent every rejected value back. 256 KiB of zeros as the ids of
POST /products/sync/bulk took 9 seconds of computing, during which the process answers nobody else, and became an
answer of 16 MiB. A body with NaN, Infinity or half of a character pair in a wrong place was answered with a 500.

The application is main.py's, built from the real modules (conftest.py), its database replaced by SQLite.
"""

import asyncio
import importlib
import json
import logging
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute

_REAL_ASYNC_CLIENT = httpx.AsyncClient  # before any test replaces it (see conftest.network)

pytestmark = pytest.mark.timeout(300)  # the first test pays for importing the whole application

MIB = 1024 * 1024
BACKEND = "https://api.actualprice.test"
JSON = {"Content-Type": "application/json"}
FORM = {"Content-Type": "multipart/form-data; boundary=x"}

LOGIN = "/api/v1/auth/login"
LOGOUT = "/api/v1/auth/logout"
EVENT = "/api/v1/prospect/analytics/event"  # public
PRODUCTS = "/api/v1/products"
BULK_SYNC = "/api/v1/products/sync/bulk"
SHOPIFY_WEBHOOK = f"/api/v1/webhooks/shopify/{uuid4()}"

IMAGE_TOO_LARGE = "Image too large. Maximum size is 10MB."
IMPORT_TOO_LARGE = (
    "These products are too large to import at once: 5 MB is the most. Split the file and import it in parts."
)


def too_large(megabytes: int) -> str:
    return f"This request is too large: {megabytes} MB is the most that can be sent here."


@pytest.fixture(scope="module")
def production(real_application_modules):
    """main.py's application, with logging, structlog and Sentry left as they were (as in test_error_contract.py)."""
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


@pytest_asyncio.fixture
async def api(production, session_factory):
    """A client of the application, on a fresh SQLite database, with an empty rate limit."""

    async def _get_session():
        async with session_factory() as session:
            yield session

    production.dependency_overrides[importlib.import_module("db.session").get_session] = _get_session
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


@pytest.fixture
def signed_in(production, api):
    """The client, signed in."""
    get_current_user = importlib.import_module("core.deps").get_current_user
    production.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=uuid4(), is_active=True)
    return api


def padded(document: dict, size: int) -> bytes:
    """The document as JSON, made `size` bytes long with spaces."""
    text = json.dumps(document).encode()
    return text + b" " * (size - len(text))


class TestATooLargeBody:
    async def test_is_refused_like_every_other_request_with_a_reason(self, production, api):
        origin = importlib.import_module("core.config").settings.cors_origins_list[0]

        response = await api.post(LOGIN, content=b" " * (MIB + 1), headers={**JSON, "Origin": origin})

        assert response.status_code == 413
        assert response.json() == {
            "detail": too_large(1),
            "error": too_large(1),
            "status_code": 413,
            "correlation_id": response.headers["x-correlation-id"],
        }
        assert response.headers["access-control-allow-origin"] == origin  # or the page could not read the reason

    async def test_of_exactly_the_limit_is_read(self, api):
        response = await api.post(LOGIN, content=padded({"email": "a@example.com", "password": "x"}, MIB), headers=JSON)

        assert response.status_code == 401  # read, and no such account

    async def test_that_does_not_say_its_size_is_read_up_to_the_limit_only(self, api):
        sent = []

        async def endless():
            while True:
                sent.append(64 * 1024)
                assert sum(sent) < 2 * MIB, "still being read"
                yield b" " * sent[-1]

        response = await api.post(LOGIN, content=endless(), headers=JSON)

        assert "content-length" not in response.request.headers
        assert response.status_code == 413
        assert sum(sent) <= MIB + 64 * 1024

    async def test_that_says_its_size_is_refused_before_anything_is_read(self, production, api):
        answers = []

        async def receive():
            raise AssertionError("the body was read")

        async def send(message):
            answers.append(message)

        scope = httpx_scope("POST", LOGIN, [(b"content-type", b"application/json"), (b"content-length", b"1048577")])
        await production(scope, receive, send)

        assert answers[0]["status"] == 413

    @pytest.mark.parametrize("said", ["many", "-5", "", "9" * 5000, "10"])
    async def test_that_says_a_wrong_size_is_counted(self, api, said):
        response = await api.post(LOGIN, content=b" " * (MIB + 1), headers={**JSON, "Content-Length": said})

        assert response.status_code == 413

    @pytest.mark.parametrize(
        "path",
        [
            "/api/v1/integrations/shopify/gdpr/customers/data_request",
            "/api/v1/integrations/shopify/gdpr/customers/redact",
            "/api/v1/integrations/shopify/gdpr/shop/redact",
            "/api/v1/integrations/shopify/billing/webhook/subscriptions-update",
            "/api/v1/integrations/shopify/billing/webhook/app-uninstalled",
            "/api/v1/payments/webhook/mnee",
        ],
    )
    async def test_is_refused_by_a_webhook_that_reads_it_itself(self, api, monkeypatch, path):
        monkeypatch.setattr(importlib.import_module("core.config").settings, "MNEE_WEBHOOK_SECRET", "a-test-secret")

        fits, does_not = [await api.post(path, content=b" " * size, headers=JSON) for size in (MIB, MIB + 1)]

        assert (fits.status_code, does_not.status_code) == (401, 413)  # not signed; not read

    async def test_does_not_keep_anybody_from_signing_out(self, api):
        response = await api.post(LOGOUT, content=b" " * (2 * MIB), headers=JSON)

        assert response.status_code == 200
        deleted = {cookie.split("=", 1)[0] for cookie in response.headers.get_list("set-cookie")}
        assert {"ssp_access_token", "ssp_refresh_token"} <= deleted

    async def test_that_no_route_reads_is_no_reason_to_refuse(self, api):
        response = await api.request("GET", "/", content=b" " * (2 * MIB))

        assert response.status_code == 200

    async def test_does_not_break_off_an_answer_that_has_begun(self, real_application_modules):
        """A streaming answer reads on to notice that the client left, and finds what the client still sends."""
        limit = importlib.import_module("core.request_body").BodyLimitMiddleware
        begun, all_sent, answers = asyncio.Event(), asyncio.Event(), []
        chunks = iter([600_000] * 4)

        async def events():
            yield "first"
            await all_sent.wait()
            yield "last"

        async def receive():
            await begun.wait()
            for size in chunks:
                return {"type": "http.request", "body": b"x" * size, "more_body": True}
            all_sent.set()
            await asyncio.Event().wait()  # still there, and silent

        async def send(message):
            answers.append(message)
            begun.set()

        await limit(StreamingResponse(events()))(httpx_scope("GET", "/", []), receive, send)

        assert b"".join(message.get("body", b"") for message in answers) == b"firstlast"


def httpx_scope(method: str, path: str, headers: list[tuple[bytes, bytes]]) -> dict:
    """What a server hands the application for a request."""
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"api.actualprice.test"), *headers],
        "client": ("203.0.113.7", 50000),
        "server": ("api.actualprice.test", 443),
    }


class TestARouteThatTakesMore:
    ROUTES = {
        "/api/v1/prospect/audit": (4, too_large(4)),
        "/api/v1/prospect/audit/pdf": (4, too_large(4)),
        "/api/v1/products/import": (5, IMPORT_TOO_LARGE),
        SHOPIFY_WEBHOOK: (10, too_large(10)),
        f"/api/v1/webhooks/woocommerce/{uuid4()}": (10, too_large(10)),
        "/api/v1/launch/analyze/stream": (11, IMAGE_TOO_LARGE),
        "/api/v1/trends-visual/analyze/with-image": (11, IMAGE_TOO_LARGE),
        "/api/v1/trends-visual/analyze/image-only": (11, IMAGE_TOO_LARGE),
        "/api/v1/visual-pricing/analyze": (11, IMAGE_TOO_LARGE),
        "/api/v1/visual-pricing/analyze-sync": (11, IMAGE_TOO_LARGE),
        "/api/v1/trust/content/analyze/batch": (5, too_large(5)),
        "/api/v1/trust/campaign/detect": (5, too_large(5)),
        "/api/v1/trust/sentiment/weighted": (5, too_large(5)),
    }

    @pytest.mark.parametrize("path", ROUTES)
    async def test_says_how_much(self, api, path):
        megabytes, reason = self.ROUTES[path]
        content, headers = (b"--x--\r\n", FORM) if reason == IMAGE_TOO_LARGE else (b"{}", JSON)

        fits, does_not = [
            await api.post(path, content=content, headers={**headers, "Content-Length": str(megabytes * MIB + more)})
            for more in (0, 1)
        ]

        assert fits.status_code != 413
        assert (does_not.status_code, does_not.json()["detail"]) == (413, reason)

    def test_no_other_route_does(self, production):
        marked = {
            route.path.replace("{integration_id}", "ID")
            for route in production.routes
            if isinstance(route, APIRoute) and hasattr(route.endpoint, "_body_limit")
        }

        assert marked == {path.replace(path[-36:], "ID") if "/webhooks/" in path else path for path in self.ROUTES}

    def test_the_largest_image_fits_with_the_other_fields(self):
        """visual pricing's form has the longest fields: features of 5,000 characters."""
        fields = {"product_name": "é" * 200, "product_price": "99999999.99", "product_features": "é" * 5000}

        request = httpx.Request("POST", BACKEND, data=fields, files={"screenshot": ("a.png", b"x" * 10 * MIB)})

        assert 10 * MIB < int(request.headers["content-length"]) < 10.1 * MIB

    async def test_a_webhook_of_a_product_with_all_the_variants_it_can_have_is_read(self, api):
        variant = {f"field_{n}": "a value of the variant" for n in range(16)}
        product = {"id": 1, "variants": [variant] * 2048, "body_html": "x" * 500_000}

        response = await api.post(SHOPIFY_WEBHOOK, json=product)

        assert int(response.request.headers["content-length"]) > 1.5 * MIB
        assert response.status_code == 404  # read; there is no such store here


class TestARefusedValue:
    @pytest.mark.parametrize(
        "document",
        [
            '{"event": NaN}',
            '{"event": [Infinity, -Infinity]}',
            '{"event": 1e400}',
            '{"event": ["\\ud800"]}',  # half of a character pair
            '"\\udfff"',
            "NaN",
        ],
    )
    async def test_that_json_cannot_carry_back_is_a_422(self, api, document):
        response = await api.post(EVENT, content=document, headers=JSON)

        assert response.status_code == 422
        assert all(set(error) == {"type", "loc", "msg"} for error in response.json()["detail"])

    async def test_is_not_sent_back(self, signed_in):
        response = await signed_in.post(PRODUCTS, json={"name": "a", "base_price": "SECRET-1", "sku": ["SECRET-2"]})

        assert response.status_code == 422
        assert "SECRET" not in response.text
        assert {tuple(error["loc"]) for error in response.json()["detail"]} >= {("body", "base_price"), ("body", "sku")}

    async def test_is_not_sent_back_with_the_keys_of_a_store(self, signed_in):
        """A field is missing, and FastAPI's own answer to that repeats the whole body."""
        keys = {"consumer_key": "ck_SECRET", "consumer_secret": "cs_SECRET"}

        response = await signed_in.post("/api/v1/integrations/woocommerce/connect", json=keys)

        assert response.status_code == 422
        assert "SECRET" not in response.text

    async def test_is_one_of_25_at_most(self, signed_in):
        response = await signed_in.post("/api/v1/products/import", json={"products": [{}] * 1000})

        errors = response.json()["detail"]
        assert response.status_code == 422
        assert len(errors) == 25
        assert errors[0]["loc"][:3] == ["body", "products", 0]

    async def test_is_described_shortly_and_in_text_that_can_be_sent(self, production):
        """A validator's own message, and the key of a dictionary, can hold what was sent."""
        handler = production.exception_handlers[RequestValidationError]
        error = {
            "type": "value_error",
            "loc": ("body", 3, "na\ud800me", "k" * 9000),
            "msg": "bad \udfff value " + "x" * 9000,
            "input": float("nan"),
            "ctx": {"error": ValueError("not JSON")},
        }

        response = await handler(None, RequestValidationError([error]))

        (described,) = json.loads(response.body)["detail"]
        assert described == {
            "type": "value_error",
            "loc": ["body", 3, "na?me", "k" * 500],
            "msg": "bad ? value " + "x" * 488,
        }


def collections(schema: dict, path: tuple = (), definitions: dict | None = None, seen: frozenset = frozenset()):
    """
    The lists and dictionaries of a request's schema (pydantic's core schema), as (path, "list" or "dict"). A step
    of a path is a field's name, "[]" for the items of a list, or "{}" for the values of a dictionary. A model that
    refuses unknown fields is a dictionary too: it has an error for each of them.
    """
    kind = schema["type"]
    definitions = definitions or {}
    if kind == "definitions":
        definitions = {definition["ref"]: definition for definition in schema["definitions"]}
    if kind == "definition-ref":
        if schema["schema_ref"] in seen:
            return
        seen, schema = seen | {schema["schema_ref"]}, definitions[schema["schema_ref"]]
        kind = schema["type"]
    if kind in ("list", "set", "frozenset", "dict"):
        yield path, "dict" if kind == "dict" else "list"
        inner, step = ("values_schema", "{}") if kind == "dict" else ("items_schema", "[]")
        yield from collections(schema.get(inner, {"type": "any"}), (*path, step), definitions, seen)
        return
    if kind == "model" and schema.get("config", {}).get("extra_fields_behavior") == "forbid":
        yield path, "dict"
    for name, field in schema.get("fields", {}).items() if kind == "model-fields" else ():
        yield from collections(field["schema"], (*path, name), definitions, seen)
    for key in ("schema", "lax_schema", "strict_schema", "json_schema", "python_schema"):
        if key in schema:
            yield from collections(schema[key], path, definitions, seen)
    for choice in (*schema.get("choices", ()), *schema.get("steps", ())):
        yield from collections(choice[0] if isinstance(choice, tuple) else choice, path, definitions, seen)


def full_of_wrong_entries(path: tuple, kind: str) -> object:
    """A body whose list or dictionary at `path` has 2,000 entries that are nothing a schema here asks for."""
    body: object = [[]] * 2000 if kind == "list" else {str(n): [] for n in range(2000)}
    for step in reversed(path):
        body = [body] if step == "[]" else {"key": body} if step == "{}" else {step: body}
    return body


class TestAListInARequest:
    def test_never_has_an_error_for_each_of_its_items(self, production):
        """
        The errors are built before any handler sees them: 1 MiB of zeros in a list took 7 seconds and 800 MB. For
        a new list: max_length, or fail_fast=True. For a new dictionary: schemas.common.at_most.
        """
        checked, unbounded = 0, []
        for route in production.routes:
            if not isinstance(route, APIRoute) or route.body_field is None:
                continue
            for path, kind in collections(route.body_field._type_adapter.core_schema):
                _, errors = route.body_field.validate(full_of_wrong_entries(path, kind), {}, loc=("body",))
                checked += 1
                if errors and len(errors) > 25:
                    unbounded.append((route.path, ".".join(path), len(errors)))

        assert unbounded == []
        assert checked >= 40  # of 42 on the day this was written

    async def test_of_zeros_is_refused_at_its_first_item(self, signed_in):
        response = await signed_in.post(BULK_SYNC, content=b'{"product_ids":[' + b"0," * 500_000 + b"0]}", headers=JSON)

        assert response.status_code == 422
        assert [error["loc"] for error in response.json()["detail"]] == [["body", "product_ids", 0]]

    @pytest.mark.parametrize(
        ("entries", "refusal"), [(1000, []), (1001, ["Value error, At most 1000 entries, not 1001"])]
    )
    def test_a_dictionary_has_a_thousand_entries_at_most(self, production, entries, refusal):
        (route,) = [route for route in production.routes if getattr(route, "path", "") == "/api/v1/pricing/simulate"]
        prices = {str(uuid4()): "9.99" for _ in range(entries)}

        _, errors = route.body_field.validate({"mock_signals": {"competitor_prices": prices}}, {}, loc=("body",))

        assert [error["msg"] for error in errors if "competitor_prices" in error["loc"]] == refusal
