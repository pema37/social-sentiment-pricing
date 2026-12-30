"""
core/sentry.py keeps what a request held out of what it sends to Sentry (2026-12-15).

The checks that need no application (tests/test_r3_mail_b_sentry_events.py has the ones on
main.py's application, with a recording transport):

  * configure_sentry() starts the SDK without request bodies and without local variables,
    with a scrubber that looks at every depth and knows this API's names, and with the
    sample rates, the integrations and the hooks it had;
  * the query string and the URL of an event's request, in every form the event format
    allows: the values of code, state, hmac and session are redacted (BUG-500), like those
    of token parameters before, and so are the values of the names the scrubber filters
    (an address, a password, an API key);
  * _before_send and _before_send_transaction take the request body and the frames'
    variables off an event that still has them (BUG-497), and leave an event of any shape
    standing: a hook that raises loses the event;
  * capture_exception and capture_message do not use the SDK's deprecated push_scope;
  * the Celery worker and beat start the SDK without its Celery integration, and what that
    integration writes of a task in the API's process is only the task's name (BUG-942).

core/logging.py and core/sentry.py are loaded from their files on conftest's mocked
settings, the way tests/test_logging_redaction.py loads them.
"""

import copy
import importlib.util
import json
import sys
import warnings
from pathlib import Path

import celery.app.trace
import pytest
import sentry_sdk
from celery import Celery
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.scrubber import DEFAULT_DENYLIST, DEFAULT_PII_DENYLIST, EventScrubber
from sentry_sdk.serializer import serialize
from sentry_sdk.transport import Transport

CORE = Path(__file__).resolve().parents[1] / "core"

FAKE_DSN = "https://public-key@sentry.invalid/1"
HOOKS = ["_before_send", "_before_send_transaction"]

TOKEN = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyLTEifQ.c2lnbmF0dXJl"
ADDRESS = "visitor.typed.this@example.com"
NEW_PASSWORD = "the-new-password-2"
SECRET = "shpat_" + "0123456789abcdef" * 2  # in parts: GitHub refuses a push that holds a token of this form
CODE = "c0de0a7hc0de0a7hc0de0a7hc0de0a7h"
STATE = "st4te-Zm9vYmFyYmF6cXV4LXN0YXRl"
HMAC = "4a7f00d5b1f2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c"
SESSION = "5e5510n0123456789abcdef0123456789abcdef0123456789abcdef012345678"
SHOP = "example-shop.myshopify.com"
HOST = "YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvZXhhbXBsZS1zaG9w"


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def core_sentry(mock_core_config, monkeypatch):
    settings = mock_core_config.settings
    settings.LOG_LEVEL, settings.LOG_FORMAT = "INFO", "json"
    settings.APP_NAME, settings.APP_VERSION, settings.ENVIRONMENT = "actualprice", "1.2.3", "staging"
    settings.SENTRY_DSN = FAKE_DSN
    settings.SENTRY_TRACES_SAMPLE_RATE, settings.SENTRY_PROFILES_SAMPLE_RATE = 0.25, 0.05
    core_logging = load("r3b_sentry_scrubbing_core_logging", CORE / "logging.py")
    monkeypatch.setitem(sys.modules, "core.logging", core_logging)
    return load("r3b_sentry_scrubbing_core_sentry", CORE / "sentry.py")


@pytest.fixture
def init_options(core_sentry, monkeypatch):
    """The options configure_sentry() starts the SDK with; the SDK itself is not started."""
    seen = {}
    monkeypatch.setattr(core_sentry.sentry_sdk, "init", lambda **options: seen.update(options))
    core_sentry.configure_sentry()
    assert seen, "configure_sentry() did not start the SDK"
    return seen


# =====================================================================
# configure_sentry()
# =====================================================================


def test_the_sdk_is_started_without_request_bodies_and_without_local_variables(init_options):
    assert init_options.get("max_request_body_size") == "never"
    assert init_options.get("include_local_variables") is False
    assert init_options.get("send_default_pii") is False


def test_the_scrubber_looks_at_every_depth_and_knows_this_apis_names(init_options):
    scrubber = init_options.get("event_scrubber")

    assert isinstance(scrubber, EventScrubber)
    assert scrubber.recursive is True
    names = set(scrubber.denylist)
    assert {name.lower() for name in DEFAULT_DENYLIST} <= names
    assert {
        "access_token",
        "refresh_token",
        "new_password",
        "current_password",
        "old_password",
        "password_hash",
        "hashed_password",
        "email",
    } <= names
    # send_default_pii is off: the names of the SDK's own scrubber for that case stay filtered
    assert {name.lower() for name in DEFAULT_PII_DENYLIST} <= names


def test_the_scrubber_filters_those_names_wherever_they_are(init_options):
    event = {
        "extra": {
            "job": "sync",
            "context": {"access_token": SECRET, "rows": [{"email": ADDRESS, "sku": "A-1"}]},
            "New_Password": NEW_PASSWORD,
        },
        "user": {"id": "42", "email": ADDRESS},
        "breadcrumbs": {
            "values": [
                {
                    "type": "http",
                    "data": {"url": "https://serpapi.com/search.json", "http.query": f"q=shoes&api_key={SECRET}"},
                }
            ]
        },
        "spans": [
            {
                "op": "http.client",
                "data": {"http.query": f"key={SECRET}&q=shoes", "sent": {"refresh_token": TOKEN, "attempt": 2}},
            }
        ],
    }
    scrubber = init_options.get("event_scrubber")
    assert isinstance(scrubber, EventScrubber)

    scrubber.scrub_event(event)
    sent = serialize(event)

    assert sent["extra"]["job"] == "sync"
    assert sent["extra"]["context"] == {"access_token": "[Filtered]", "rows": [{"email": "[Filtered]", "sku": "A-1"}]}
    assert sent["extra"]["New_Password"] == "[Filtered]"
    assert sent["user"] == {"id": "42", "email": "[Filtered]"}
    assert sent["breadcrumbs"]["values"][0]["data"] == {
        "url": "https://serpapi.com/search.json",
        "http.query": "[Filtered]",
    }
    assert sent["spans"][0]["data"] == {
        "http.query": "[Filtered]",
        "sent": {"refresh_token": "[Filtered]", "attempt": 2},
    }
    text = json.dumps(sent)
    for secret in (SECRET, ADDRESS, NEW_PASSWORD, TOKEN):
        assert secret not in text


def test_the_sample_rates_the_integrations_and_the_hooks_are_as_before(core_sentry, init_options):
    assert init_options["dsn"] == FAKE_DSN
    assert init_options["environment"] == "staging"
    assert init_options["release"] == "actualprice@1.2.3"
    assert (init_options["traces_sample_rate"], init_options["profiles_sample_rate"]) == (0.25, 0.05)
    assert [type(integration).__name__ for integration in init_options["integrations"]] == [
        "FastApiIntegration",
        "SqlalchemyIntegration",
        "RedisIntegration",
        "CeleryIntegration",
        "_LoggingIntegration",
    ]
    assert init_options["integrations"][0].transaction_style == "endpoint"
    assert init_options["before_send"] is core_sentry._before_send
    assert init_options["before_send_transaction"] is core_sentry._before_send_transaction


def test_without_a_dsn_the_sdk_is_not_started(core_sentry, mock_core_config, monkeypatch):
    started = []
    monkeypatch.setattr(core_sentry.sentry_sdk, "init", lambda **options: started.append(options))
    mock_core_config.settings.SENTRY_DSN = None

    core_sentry.configure_sentry()

    assert started == []


# =====================================================================
# The request's query string and URL
# =====================================================================


@pytest.mark.parametrize("hook", HOOKS)
def test_the_code_state_and_hmac_of_an_oauth_callback_are_redacted(core_sentry, hook):
    event = {
        "transaction": "api.v1.routes.integrations.oauth.oauth_callback",
        "request": {
            "method": "GET",
            "url": "https://api.actualprice.test/api/v1/integrations/oauth/callback",
            "query_string": f"code={CODE}&hmac={HMAC}&host={HOST}&shop={SHOP}&state={STATE}&timestamp=1797324643",
            "headers": {"host": "api.actualprice.test"},
        },
    }

    result = getattr(core_sentry, hook)(event, {})

    assert result["request"] == {
        "method": "GET",
        "url": "https://api.actualprice.test/api/v1/integrations/oauth/callback",
        "query_string": f"code=[REDACTED]&hmac=[REDACTED]&host={HOST}&shop={SHOP}&state=[REDACTED]&timestamp=1797324643",
        "headers": {"host": "api.actualprice.test"},
    }


@pytest.mark.parametrize(
    ("query_string", "scrubbed"),
    [
        # as text and as bytes: Shopify's redirects, the embedded app's parameters, the billing return
        (f"code={CODE}&state={STATE}", "code=[REDACTED]&state=[REDACTED]"),
        (
            f"embedded=1&hmac={HMAC}&id_token={TOKEN}&locale=en&session={SESSION}&shop={SHOP}".encode(),
            f"embedded=1&hmac=[REDACTED]&id_token=[REDACTED]&locale=en&session=[REDACTED]&shop={SHOP}",
        ),
        (f"charge_id=12345&shop={SHOP}&state={STATE}", f"charge_id=12345&shop={SHOP}&state=[REDACTED]"),
        # a name in any case, a value that holds "="
        (f"Code={CODE}&STATE={STATE}&Hmac={HMAC}", "Code=[REDACTED]&STATE=[REDACTED]&Hmac=[REDACTED]"),
        (f"state={STATE}==&shop={SHOP}", f"state=[REDACTED]&shop={SHOP}"),
        # whole names only: a name that merely contains one of them is not a secret
        ("status_code=404&state_code=CA&postcode=1234", "status_code=404&state_code=CA&postcode=1234"),
        # the names the scrubber filters: an address, a password, an API key
        (f"email={ADDRESS}&category=shoes", "email=[REDACTED]&category=shoes"),
        (f"api_key={SECRET}&password={NEW_PASSWORD}&q=red+shoes", "api_key=[REDACTED]&password=[REDACTED]&q=red+shoes"),
        # tokens, as before: a parameter with "token" in its name, and one inside another's value
        (f"token={TOKEN}&channel=prices", "token=[REDACTED]&channel=prices"),
        (f"next=/ws?token={TOKEN}&page=2", "next=/ws?token=[REDACTED]&page=2"),
        # nothing to redact
        ("page=2&sort=price", "page=2&sort=price"),
        ("", ""),
        # as a dict and as a list of pairs
        (
            {"code": CODE, "state": STATE, "hmac": HMAC, "session": SESSION, "email": ADDRESS, "shop": SHOP},
            {
                "code": "[REDACTED]",
                "state": "[REDACTED]",
                "hmac": "[REDACTED]",
                "session": "[REDACTED]",
                "email": "[REDACTED]",
                "shop": SHOP,
            },
        ),
        (
            [["code", CODE], ("State", STATE), ["access_token", TOKEN], ["shop", SHOP]],
            [["code", "[REDACTED]"], ["State", "[REDACTED]"], ["access_token", "[REDACTED]"], ["shop", SHOP]],
        ),
    ],
)
def test_the_secret_parameters_of_every_form_of_query_string_are_redacted(core_sentry, query_string, scrubbed):
    event = core_sentry._before_send({"request": {"query_string": query_string}}, {})

    assert event["request"]["query_string"] == scrubbed


@pytest.mark.parametrize(
    ("url", "scrubbed"),
    [
        (
            f"https://api.actualprice.test/api/v1/integrations/oauth/callback?code={CODE}&shop={SHOP}&state={STATE}",
            f"https://api.actualprice.test/api/v1/integrations/oauth/callback?code=[REDACTED]&shop={SHOP}&state=[REDACTED]",
        ),
        (
            f"https://api.actualprice.test/install?hmac={HMAC}&shop={SHOP}#top",
            f"https://api.actualprice.test/install?hmac=[REDACTED]&shop={SHOP}#top",
        ),
        (
            f"wss://api.actualprice.test/api/v1/ws/prices?token={TOKEN}",
            "wss://api.actualprice.test/api/v1/ws/prices?token=[REDACTED]",
        ),
        ("https://api.actualprice.test/api/v1/products?page=2", "https://api.actualprice.test/api/v1/products?page=2"),
        ("https://api.actualprice.test/api/v1/state/code", "https://api.actualprice.test/api/v1/state/code"),
    ],
)
def test_the_secret_parameters_of_a_url_are_redacted(core_sentry, url, scrubbed):
    event = core_sentry._before_send_transaction({"transaction": "t", "request": {"url": url}}, {})

    assert event["request"]["url"] == scrubbed


# =====================================================================
# The addresses of outgoing requests (BUG-1015)
# =====================================================================


@pytest.mark.parametrize("hook", HOOKS)
@pytest.mark.parametrize(
    ("address", "cut"),
    [
        (f"https://hooks.example.test/services/{CODE}", "https://hooks.example.test"),
        (f"https://hooks.example.test:8443/bot{CODE}/send?key={CODE}#{CODE}", "https://hooks.example.test:8443"),
        (f"https://hooks.example.test?key={CODE}", "https://hooks.example.test"),
        (f"https://user:{CODE}@hooks.example.test/{CODE}", "https://hooks.example.test"),
        # what the SDK makes of a user and a password
        (f"https://[Filtered]:[Filtered]@hooks.example.test/{CODE}", "https://hooks.example.test"),
        (f"http://[2001:db8::1]:8080/{CODE}", "http://[2001:db8::1]:8080"),
        (f"https://hooks.example.test/a b\n{CODE}", "https://hooks.example.test"),
        # not to be read
        (f"hooks.example.test/services/{CODE}", "[REDACTED]"),
        (f"https:/hooks.example.test/{CODE}", "[REDACTED]"),
        (f"https://hooks.example.test:port/{CODE}", "[REDACTED]"),
        (f"https://hooks.example.test\\{CODE}", "[REDACTED]"),
        (f"/services/{CODE}", "[REDACTED]"),
        ("[Filtered]", "[REDACTED]"),
    ],
)
def test_an_outgoing_request_keeps_only_the_origin_of_its_address(core_sentry, hook, address, cut):
    def data():
        return {
            "http.method": "POST",
            "url": address,
            "http.query": CODE,
            "http.fragment": CODE,
            "http.response.status_code": 200,
            "reason": "OK",
        }

    span = {"op": "http.client", "description": f"POST {address}", "span_id": "1"}
    event = {
        "transaction": "t",
        "breadcrumbs": {"values": [{"type": "http", "category": "httplib", "data": data()}]},
        "spans": [{**span, "data": data()}],
        "contexts": {"trace": {**span, "data": data()}},
    }

    result = getattr(core_sentry, hook)(event, {})

    kept = {"http.method": "POST", "url": cut, "http.response.status_code": 200, "reason": "OK"}
    assert result == {
        "transaction": "t",
        "breadcrumbs": {"values": [{"type": "http", "category": "httplib", "data": kept}]},
        "spans": [{**span, "description": f"POST {cut}", "data": kept}],
        "contexts": {"trace": {**span, "description": f"POST {cut}", "data": kept}},
    }


@pytest.mark.parametrize("hook", HOOKS)
def test_what_is_no_outgoing_request_keeps_its_description_and_data(core_sentry, hook):
    event = {
        "transaction": "t",
        "breadcrumbs": {"values": [{"type": "redis", "message": "GET a/b", "data": {"url": "/a/b"}}, None]},
        "spans": [{"op": "db", "description": "SELECT a / b", "data": {"url": "/a/b"}}, None],
        "contexts": {"trace": {"op": "http.server", "description": "GET /a/b"}},
    }
    before = copy.deepcopy(event)

    assert getattr(core_sentry, hook)(event, {}) == before


# =====================================================================
# The second layer: a body or a frame's variables that an event still has
# =====================================================================


def _frames() -> list[dict]:
    return [
        {
            "function": "reset_password",
            "lineno": 12,
            "vars": {"payload": "ResetPasswordRequest()", "body": NEW_PASSWORD},
        },
        {"function": "update_price", "lineno": 294, "vars": {"access_token": SECRET}},
        {"function": "commit", "lineno": 7},
    ]


WITHOUT_VARIABLES = [
    {"function": "reset_password", "lineno": 12},
    {"function": "update_price", "lineno": 294},
    {"function": "commit", "lineno": 7},
]


@pytest.mark.parametrize("hook", HOOKS)
def test_a_request_body_and_frame_variables_are_taken_off_an_event_that_still_has_them(core_sentry, hook):
    event = {
        "transaction": "api.v1.routes.auth.reset_password",
        "request": {
            "method": "POST",
            "url": "https://api.actualprice.test/api/v1/auth/reset-password",
            "data": {"token": TOKEN, "new_password": NEW_PASSWORD},
            "headers": {"host": "api.actualprice.test"},
        },
        "exception": {
            "values": [
                {"type": "RuntimeError", "value": "database went away", "stacktrace": {"frames": _frames()}},
                {"type": "KeyError", "value": "'x'"},
            ]
        },
        "threads": {"values": [{"id": 1, "stacktrace": {"frames": _frames()}}]},
        "stacktrace": {"frames": _frames()},
    }

    result = getattr(core_sentry, hook)(event, {})

    assert result["request"] == {
        "method": "POST",
        "url": "https://api.actualprice.test/api/v1/auth/reset-password",
        "headers": {"host": "api.actualprice.test"},
    }
    assert result["exception"]["values"] == [
        {"type": "RuntimeError", "value": "database went away", "stacktrace": {"frames": WITHOUT_VARIABLES}},
        {"type": "KeyError", "value": "'x'"},
    ]
    assert result["threads"] == {"values": [{"id": 1, "stacktrace": {"frames": WITHOUT_VARIABLES}}]}
    assert result["stacktrace"] == {"frames": WITHOUT_VARIABLES}
    text = json.dumps(result)
    for secret in (TOKEN, NEW_PASSWORD, SECRET):
        assert secret not in text


@pytest.mark.parametrize("hook", HOOKS)
@pytest.mark.parametrize(
    "event",
    [
        {"message": "something happened", "level": "error"},
        {"request": None, "exception": None, "threads": None, "stacktrace": None},
        {
            "request": "GET /",
            "exception": {"values": None},
            "threads": {"values": "none"},
            "stacktrace": {"frames": None},
        },
        {"request": {"query_string": None, "url": None}, "exception": {"values": [None, {"stacktrace": None}]}},
        {"breadcrumbs": None, "spans": None, "contexts": None},
        {"breadcrumbs": {"values": None}, "spans": "none", "contexts": {"trace": None}},
        {"breadcrumbs": [{"type": "http", "data": None}], "spans": [{"op": "http.client", "description": None}]},
        {"exception": [{"type": "RuntimeError", "stacktrace": {"frames": ["not a frame", {"function": "f"}]}}]},
        {"extra": None},
        {"extra": "none", "exception": {"values": [{"type": "ValueError", "mechanism": None}]}},
    ],
)
def test_an_event_of_any_shape_is_passed_on(core_sentry, hook, event):
    """A hook that raises loses the event: the SDK drops what its hook did not return."""
    before = copy.deepcopy(event)

    assert getattr(core_sentry, hook)(event, {}) == before


def test_the_older_list_form_of_exceptions_loses_its_frame_variables_too(core_sentry):
    event = {"exception": [{"type": "RuntimeError", "stacktrace": {"frames": _frames()}}]}

    result = core_sentry._before_send(event, {})

    assert result["exception"] == [{"type": "RuntimeError", "stacktrace": {"frames": WITHOUT_VARIABLES}}]


# =====================================================================
# Celery tasks (BUG-942)
# =====================================================================

TASK = "workers.tasks.sync_tasks.sync_integration_products"
BROKER = f"memory://broker-user:{SECRET}@"  # not beside a task here: its lines of source go with the frames


class Recorder(Transport):
    """A Sentry transport that keeps every envelope the SDK would send, and sends nothing."""

    def __init__(self, options=None):
        super().__init__(options)
        self.envelopes = []

    def capture_envelope(self, envelope) -> None:
        self.envelopes.append(envelope)


def test_the_worker_and_beat_start_the_sdk_without_its_celery_integration(core_sentry, init_options, monkeypatch):
    seen, silent = {}, []
    monkeypatch.setattr(core_sentry.sentry_sdk, "init", lambda **options: seen.update(options))
    monkeypatch.setattr(core_sentry, "ignore_logger", silent.append, raising=False)

    core_sentry.configure_sentry()
    # Their lines repeat an exception that is reported (BUG-834); all others make events in the API
    assert silent == ["core.exception_handlers", "core.middleware"]
    silent.clear()
    core_sentry.configure_sentry(in_celery=True)

    assert {"celery.app.trace", "celery.worker.request"} <= set(silent)
    assert not [name for name in silent if name.startswith("core.")]
    integrations = [type(integration).__name__ for integration in seen["integrations"]]
    assert integrations == ["FastApiIntegration", "SqlalchemyIntegration", "RedisIntegration", "_LoggingIntegration"]
    # Left out of the list alone, it would come back: the SDK enables it wherever Celery is installed
    assert seen["disabled_integrations"] == [CeleryIntegration]
    # Everything else is as in the API (the scrubber is a new object each time)
    for name in set(init_options) - {"integrations", "disabled_integrations", "event_scrubber"}:
        assert seen[name] == init_options[name], name


@pytest.mark.parametrize("hook", HOOKS)
@pytest.mark.parametrize(
    ("job", "sent"),
    [
        ({"task_name": TASK, "args": [ADDRESS], "kwargs": {"shop": SHOP, "key": SECRET}}, {"task_name": TASK}),
        ({"task_name": TASK}, {"task_name": TASK}),
        ({"args": [ADDRESS]}, {"task_name": None}),
        (f"{TASK}({ADDRESS!r})", {"task_name": None}),
        ([ADDRESS, SECRET], {"task_name": None}),
    ],
)
def test_of_a_task_only_its_name_is_sent(core_sentry, hook, job, sent):
    """The SDK's Celery integration puts the task's arguments on every event and transaction of a task."""
    event = {"tags": {"celery_task_id": "6d89e3c5"}, "extra": {"celery-job": job, "sys.argv": ["uvicorn"]}}

    result = getattr(core_sentry, hook)(event, {})

    assert result == {
        "tags": {"celery_task_id": "6d89e3c5"},
        "extra": {"celery-job": sent, "sys.argv": ["uvicorn"]},
    }


def test_nothing_the_sdks_celery_integration_writes_holds_what_a_task_was_given(
    core_sentry, mock_core_config, monkeypatch
):
    """The installed integration, as the API starts it, around a task that fails; every transaction is sent."""
    mock_core_config.settings.SENTRY_TRACES_SAMPLE_RATE = 1.0
    recorder, real_init = Recorder({"dsn": FAKE_DSN}), sentry_sdk.init
    monkeypatch.setattr(sentry_sdk, "init", lambda **options: real_init(**{**options, "transport": recorder}))
    app = Celery("t", broker=BROKER, backend="cache+memory://", set_as_current=False)

    @app.task(name=TASK, shared=False)
    def sync(address, *, key):
        raise ValueError(f"{address} is not a shop")

    request = {
        "id": "6d89e3c5",
        "args": [ADDRESS],
        "kwargs": {"key": SECRET},
        "headers": {"shop": SHOP},
        "delivery_info": {"exchange": "", "routing_key": "sync"},
    }
    try:
        core_sentry.configure_sentry()
        assert sentry_sdk.get_client().get_integration(CeleryIntegration) is not None
        celery.app.trace.build_tracer(TASK, sync, app=app)("6d89e3c5", [ADDRESS], {"key": SECRET}, request)
    finally:
        sentry_sdk.get_client().close()
        sentry_sdk.get_global_scope().set_client(None)

    events = [event for envelope in recorder.envelopes if (event := envelope.get_event())]
    transactions = [event for envelope in recorder.envelopes if (event := envelope.get_transaction_event())]
    [failure] = [event for event in events if "exception" in event]
    [run] = transactions
    for sent in (failure, run):
        assert sent["transaction"] == TASK
        assert sent["tags"]["celery_task_id"] == "6d89e3c5"
        assert sent["extra"]["celery-job"] == {"task_name": TASK}
    assert [(e["type"], e["value"]) for e in failure["exception"]["values"]] == [("ValueError", "")]
    text = "\n".join(envelope.serialize().decode() for envelope in recorder.envelopes)
    for secret in (ADDRESS, SECRET, SHOP, "broker-user"):
        assert secret not in text


# =====================================================================
# capture_exception() and capture_message()
# =====================================================================


def test_capture_exception_and_capture_message_do_not_use_the_deprecated_push_scope(core_sentry):
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        core_sentry.capture_exception(RuntimeError("something failed"), path="/somewhere")
        core_sentry.capture_message("something happened", level="warning", job="nightly")
