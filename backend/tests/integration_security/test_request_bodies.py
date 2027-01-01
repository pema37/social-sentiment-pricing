"""
What the application reads of a request's body, and what it says about one it refuses (BUG-362).

Until 2026-12-24 nothing bounded a body, and a 422 sent every rejected value back. 256 KiB of zeros as the ids of
POST /products/sync/bulk took 9 seconds of computing, during which the process answers nobody else, and became an
answer of 16 MiB. A body with NaN, Infinity or half of a character pair in a wrong place was answered with a 500.
A form of 57 KB with nothing but short fields took 17 seconds until 2026-12-29 (TestAForm), and an address or headers
with thousands of names took seconds as well (TestAnAddressAndHeaders).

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
URLENCODED = {"Content-Type": "application/x-www-form-urlencoded"}

LOGIN = "/api/v1/auth/login"
LOGIN_FORM = "/api/v1/auth/login/oauth"
LOGOUT = "/api/v1/auth/logout"
EVENT = "/api/v1/prospect/analytics/event"  # public
PRODUCTS = "/api/v1/products"
BULK_SYNC = "/api/v1/products/sync/bulk"
SHOPIFY_WEBHOOK = f"/api/v1/webhooks/shopify/{uuid4()}"
WITH_IMAGE = "/api/v1/trends-visual/analyze/with-image"

FORM_TOO_LARGE = "This form is too large or has too many fields."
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

    @pytest.mark.parametrize("says_its_size", [True, False])
    async def test_does_not_keep_an_answer_from_beginning(self, real_application_modules, says_its_size):
        """A streaming answer begins to listen for the client's leaving a moment before it sends anything."""
        limit = importlib.import_module("core.request_body").BodyLimitMiddleware
        body, answers = iter([] if says_its_size else [b"x" * (MIB + 1)]), []
        headers = [(b"content-length", b"%d" % (MIB + 1))] if says_its_size else []

        async def events():
            yield "first"
            yield "last"

        async def receive():
            for piece in body:
                return {"type": "http.request", "body": piece, "more_body": True}
            await asyncio.Event().wait()  # still there, and silent

        async def send(message):
            answers.append(message)

        await limit(StreamingResponse(events()))(httpx_scope("GET", "/", headers), receive, send)

        assert answers[0]["status"] == 200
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
        """visual pricing's form has the longest fields: features of 2,000 characters."""
        fields = {"product_name": "é" * 200, "product_price": "99999999.99", "product_features": "é" * 2000}

        request = httpx.Request("POST", BACKEND, data=fields, files={"screenshot": ("a.png", b"x" * 10 * MIB)})

        assert 10 * MIB < int(request.headers["content-length"]) < 10.1 * MIB

    async def test_a_webhook_of_a_product_with_all_the_variants_it_can_have_is_read(self, api):
        variant = {f"field_{n}": "a value of the variant" for n in range(16)}
        product = {"id": 1, "variants": [variant] * 2048, "body_html": "x" * 500_000}

        response = await api.post(SHOPIFY_WEBHOOK, json=product)

        assert int(response.request.headers["content-length"]) > 1.5 * MIB
        assert response.status_code == 404  # read; there is no such store here


class TestAnAddressAndHeaders:
    """FastAPI goes through all of them once for each name it does not know: 4,000 names took over a second."""

    INSTALL = "/api/v1/integrations/shopify/install"  # public, and refuses what has no shop (422)

    async def test_have_two_hundred_parameters_at_most(self, production, api):
        origin = importlib.import_module("core.config").settings.cors_origins_list[0]
        names = [f"n{number}=1" for number in range(201)]

        most = await api.get(f"{self.INSTALL}?{'&'.join(names[:200])}")
        more = await api.get(f"{self.INSTALL}?{'&'.join(names)}", headers={"Origin": origin})

        assert most.status_code == 422
        assert more.status_code == 414
        assert more.json() == {
            "detail": "This address has too many parameters: 200 is the most.",
            "error": "This address has too many parameters: 200 is the most.",
            "status_code": 414,
            "correlation_id": more.headers["x-correlation-id"],
        }
        assert more.headers["access-control-allow-origin"] == origin

    async def test_have_two_hundred_headers_at_most(self, api):
        own = len(api.build_request("GET", self.INSTALL).headers.raw)
        headers = [(f"X-{number}", "1") for number in range(201 - own)]

        most = await api.get(self.INSTALL, headers=headers[1:])
        more = await api.get(self.INSTALL, headers=headers)

        assert most.status_code == 422
        assert more.status_code == 431
        assert more.json()["detail"] == "This request has too many headers: 200 is the most."

    @pytest.mark.parametrize(
        ("kind", "answer"),
        [("http", ["http.response.start", "http.response.body"]), ("websocket", ["websocket.close"])],
    )
    async def test_are_counted_before_the_application_is_asked(self, real_application_modules, kind, answer):
        async def application(scope, receive, send):
            raise AssertionError("the application was asked")

        sent = []

        async def send(message):
            sent.append(message)

        middleware = importlib.import_module("core.request_body").BodyLimitMiddleware(application)
        await middleware({**httpx_scope("GET", LOGIN, []), "type": kind, "query_string": b"a&" * 4000}, None, send)

        assert [message["type"] for message in sent] == answer
        assert sent[0].get("status", 414) == 414

    @pytest.mark.parametrize("kind", ["websocket", "lifespan"])
    async def test_leave_a_websocket_and_the_start_of_the_application_alone(self, real_application_modules, kind):
        scope = {**httpx_scope("GET", LOGIN, []), "query_string": b"token=1"} if kind == "websocket" else {}
        seen = []

        async def application(*handed_on):
            seen.append(handed_on)

        middleware = importlib.import_module("core.request_body").BodyLimitMiddleware(application)
        await middleware({**scope, "type": kind}, "receive", "send")

        assert seen == [({**scope, "type": kind}, "receive", "send")]

    @pytest.mark.parametrize(
        "content_type", ["application/json", "text/plain", "", "application/x-www-form-urlencoded"]
    )
    async def test_of_the_content_type_only_the_type_is_handed_on(self, real_application_modules, content_type):
        """
        The framework parses the Content-Type of whatever is sent to a form's route, also without a body: 60,000
        semicolons behind "application/json" took it four seconds. A form with files keeps its boundary (TestAForm).
        """
        headers = [(b"Content-Type", content_type.encode() + b"; charset=utf-8;;;"), (b"accept", b"*/*;q=0.8")]
        seen = []

        async def application(scope, receive, send):
            seen.extend(scope["headers"])

        middleware = importlib.import_module("core.request_body").BodyLimitMiddleware(application)
        await middleware(httpx_scope("POST", LOGIN_FORM, headers), None, None)

        assert seen[1:] == [(b"Content-Type", content_type.encode()), (b"accept", b"*/*;q=0.8")]


class TestAForm:
    """
    A form is read before the rate limit and the sign-in are looked at. Its parsers take their time for each field and
    each byte of a part's headers, so all of that has 4 KiB; what a part holds goes by the route's limit.
    """

    PART = b'--x\r\nContent-Disposition: form-data; name="product"'
    MADE_OF = {
        "names": (URLENCODED, b"&".join(b"%x" % n for n in range(1500))),
        "nothing": (URLENCODED, b"&;" * 2500),
        "one long value": (URLENCODED, b"username=" + b"%41" * 1500),
        "a long header": (FORM, PART + b";" * 5000 + b"\r\n\r\nshirt\r\n--x--\r\n"),
        "short headers": (FORM, PART + b"\r\na:b" * 1000 + b"\r\n\r\nshirt\r\n--x--\r\n"),
        "headers that do not end": (FORM, PART + b"\r\na:b" * 1000),
        "parts": (FORM, (PART + b"\r\n\r\nshirt\r\n") * 100 + b"--x--\r\n"),
        "line breaks before the first part": (FORM, b"\r\n" * 2500 + PART + b"\r\n\r\nshirt\r\n--x--\r\n"),
        "line breaks after the last part": (FORM, PART + b"\r\n\r\nshirt\r\n--x--" + b"\r\n" * 2500),
        "the boundary with something behind it": (FORM, PART + b"\r\n\r\n" + b"\r\n--xy" * 1000 + b"\r\n--x--\r\n"),
    }

    # What comes in pieces is parsed as it comes, and these the parsers refuse before their 4 KiB are full:
    # python-multipart takes eight headers for a part, and Starlette a thousand fields.
    BY_THE_PARSER = {
        **dict.fromkeys(["short headers", "headers that do not end"], (400, "There was an error parsing the body")),
        **dict.fromkeys(["names", "nothing"], (400, "Too many fields. Maximum number of fields is 1000.")),
    }

    @pytest.mark.parametrize("path", [LOGIN_FORM, WITH_IMAGE])
    @pytest.mark.parametrize("made_of", MADE_OF)
    async def test_of_more_than_that_is_refused(self, api, path, made_of):
        headers, body = self.MADE_OF[made_of]

        async def in_pieces():
            for start in range(0, len(body), 77):
                yield body[start : start + 77]

        whole, pieces = [await api.post(path, content=content, headers=headers) for content in (body, in_pieces())]

        assert (whole.status_code, whole.json()["detail"]) == (413, FORM_TOO_LARGE)
        in_pieces_it_is = self.BY_THE_PARSER.get(made_of, (413, FORM_TOO_LARGE))
        assert (pieces.status_code, pieces.json()["detail"]) == in_pieces_it_is

    @pytest.mark.parametrize(
        "content_types",
        [["Application/X-WWW-Form-Urlencoded"], ["application/x-www-form-urlencoded", "application/json"]],
    )
    async def test_is_one_whenever_the_framework_takes_it_for_one(self, api, content_types):
        headers = [("Content-Type", content_type) for content_type in content_types]

        response = await api.post(LOGIN_FORM, content=self.MADE_OF["names"][1], headers=headers)

        assert (response.status_code, response.json()["detail"]) == (413, FORM_TOO_LARGE)

    async def test_that_is_too_large_for_the_route_is_refused_with_the_routes_reason(self, api):
        body = self.PART + b'; filename="a.png"\r\n\r\n' + bytes(11 * MIB)

        response = await api.post(WITH_IMAGE, content=body, headers=FORM)

        assert (response.status_code, response.json()["detail"]) == (413, IMAGE_TOO_LARGE)

    async def test_that_begins_with_a_line_break_is_read(self, api):
        """As the parser does, which skips it. Upload code written by hand sends one before each boundary."""
        body = b"\r\n" + self.PART + b'; filename="a.png"\r\n\r\n' + bytes(MIB) + b"\r\n--x--\r\n"

        response = await api.post(WITH_IMAGE, content=body, headers=FORM)

        assert (response.status_code, response.json()["detail"]) == (401, "Could not validate credentials")

    async def test_with_every_field_and_a_long_file_name_is_read(self, signed_in):
        fields = {
            "product": "é" * 200,
            "category": "é" * 200,
            "sentiment_score": "-0.123456789",
            "volume_24h": "9" * 15,
        }
        fields |= dict.fromkeys(["sentiment_trend", "volume_trend", "social_trend", "competitor_activity"], "stable")
        fields |= dict.fromkeys(["market_position", "seasonality"], "normal")
        fields |= dict.fromkeys(["price_change_7d", "price_change_30d"], "-12.5") | {"social_mentions": "123456"}
        file = ("図" * 255, bytes(range(256)) * 4096 * 9, "image/tiff")  # 9 MiB, and no image

        response = await signed_in.post(WITH_IMAGE, data=fields, files={"image": file})

        assert (response.status_code, response.json()["detail"]) == (
            400,
            "File must be an image (PNG, JPEG, or WebP)",
        )

    @pytest.mark.parametrize("kind", ["application/x-www-form-urlencoded; charset=UTF-8", "multipart/form-data"])
    async def test_to_sign_in_with_is_read(self, api, kind):
        fields = {"grant_type": "password", "username": "a" * 300 + "@example.com", "password": "pä55 &;=%" * 12}
        request = httpx.Request("POST", BACKEND, data=fields, files=[] if "x-www" in kind else [("x", b"")])
        content_type = kind if "x-www" in kind else request.headers["content-type"]

        response = await api.post(LOGIN_FORM, content=request.read(), headers={"Content-Type": content_type})

        assert (response.status_code, response.json()["detail"]) == (401, "Incorrect email or password")

    @pytest.mark.parametrize(
        "parameters", ["; boundary=x; charset=punycode", '; boundary=x; boundary="y"', ";" * 30_000]
    )
    async def test_with_an_odd_content_type_loses_its_parameters(self, api, parameters):
        """The parser works through a long one as slowly as through a header, and "punycode" takes long to decode."""
        body = self.PART + b"\r\n\r\nshirt\r\n--x--\r\n"

        response = await api.post(
            WITH_IMAGE, content=body, headers={"Content-Type": f"multipart/form-data{parameters}"}
        )

        assert (response.status_code, response.json()["detail"]) == (400, "Missing boundary in multipart.")

    @pytest.mark.parametrize("boundary", ["x", "----WebKitFormBoundaryAbC123", "a'b(c)d+e_f,g-h.i/j:k=l?m", "b" * 70])
    @pytest.mark.parametrize("quote", ["", '"'])
    def test_is_split_where_the_parser_splits_it(self, real_application_modules, boundary, quote):
        module = importlib.import_module("core.request_body")
        parse = importlib.import_module("python_multipart.multipart").parse_options_header
        content_type = f"multipart/form-data; boundary={quote}{boundary}{quote}".encode()

        assert module._MULTIPART.fullmatch(content_type)[2] == parse(content_type)[1][b"boundary"] == boundary.encode()

    def test_is_counted_the_same_wherever_it_is_cut(self, real_application_modules):
        module = importlib.import_module("core.request_body")
        headers = [b'--x\r\nContent-Disposition: form-data; name="a"', b"--x\r\nA: b\r\nC: d", b"--x"]
        contents = [b"--x\r\n\r\n--\r\n--y\r\n\r\n-x", b"", b"-" * 40]  # no boundary: one has a line break before it
        body = b"".join(h + b"\r\n\r\n" + c + b"\r\n" for h, c in zip(headers, contents, strict=True)) + b"--x--\r\n"
        body = b"\r\n\r\n" + body  # what comes before the first part is counted, and does not hide it
        counts = set()

        for first in range(len(body) + 1):
            for second in range(first, len(body) + 1):
                parts = module._FormParts(b"x")
                counts.add([parts.count(piece) for piece in (body[:first], body[first:second], body[second:])][-1])

        assert counts == {len(b"\r\n\r\n") + sum(map(len, headers)) + len(b"--x--\r\n")}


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

    @pytest.mark.parametrize(
        ("path", "field", "value", "text"),
        [
            (PRODUCTS, "image_url", "x" * 8_001, "The image URL can have at most 8,000 characters. "),
            ("/api/v1/pricing/rules", "applies_to_products", ["x"] * 3_001, "A rule can have at most 3,000 products. "),
        ],
        ids=["product", "rule"],
    )
    async def test_says_in_words_what_is_too_long(self, signed_in, path, field, value, text):
        """A page shows the merchant the text alone: "List should have at most ..." named no field (BUG-675)."""
        response = await signed_in.post(path, json={field: value})

        assert response.status_code == 422
        (error,) = [error for error in response.json()["detail"] if error["loc"] == ["body", field]]
        assert error["msg"].startswith(text)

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
