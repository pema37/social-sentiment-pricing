"""
The warning and error lines of api/, core/ and services/ do not tell what an exception said
(BUG-711, 2026-12-24).

The text of a library's exception can hold SQL with its parameters, a store's or a provider's
answer, or a URL with a key in it, and the log lines go to Railway and to Sentry. A line names what
failed, the ids it is about and the exception's type. The traceback of logger.exception and
exc_info may stay, core/logging.py takes the texts off it; the message beside it may not repeat them.

1. TestTheThreeFolders reads every module of the three folders as text (nothing is imported) and
   finds each line of level warning or above that formats a text (Scan says what counts as one).
   OWN_ERRORS are the exceptions whose text is always this application's own; ALLOWED are the
   other places whose text is, each with the reason.
2. TestTheScan tries the scan on small examples.
3. TestTheHelpers gives the functions the scan trusts (SAFE_CALLS) an exception with a secret.
4. The other classes run lines that told a library's, a store's or a provider's text before.

The lines of backend/workers are not read here.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import functools
import importlib
import logging
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from pydantic import BaseModel, model_validator
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.exc import IntegrityError, OperationalError

BACKEND = Path(__file__).resolve().parents[2]
FOLDERS = ("api", "core", "services")

# Exceptions of this application whose text is its own wherever they are raised, as an except clause
# writes them. test_the_own_errors_are_never_given_an_exceptions_text holds them to it. What such an
# error was raised from (__cause__) is a library's again.
OWN_ERRORS = {
    "safe_fetch.SafeFetchError": "a fixed sentence written in core/safe_fetch.py (its docstring)",
    "safe_fetch.UnsafeUrlError": "a SafeFetchError",
    "safe_fetch.UnresolvableHostError": "a SafeFetchError",
    "safe_fetch.ResponseRefusedError": "a SafeFetchError",
    "RevocationStoreError": "the type of the failure, nothing else (core/token_revocation.py)",
    "ws_tickets.TicketStoreError": "the type of the failure, nothing else (core/ws_tickets.py)",
    "_OwnerStoreError": "the type of the failure, nothing else (api/v1/routes/sentiment/tasks.py)",
    "ProductFetchError": "the type of the failure, nothing else (services/integration/exceptions.py)",
    "ApprovalError": "written for the merchant: why a recommendation was not approved or applied",
    "CredentialsInvalidError": "its detail is a fixed text: why the stored credentials cannot be used",
    "ProductSkippedError": "written for this log: the SKU and the ids of the products involved",
    "_NoTotalError": "written for this log: fixed words and counts (services/integration/shopify_orders.py)",
    "_UnusableProductListError": "one of the ERROR_* texts of services/integration/shopify_products.py",
}

# Attributes of an exception that hold a number or a word chosen by the code that raised it.
SAFE_ATTRIBUTES = frozenset({"agent", "api_name", "code", "retry_after", "status", "status_code"})

# Calls whose result says nothing of the text of the exception they are given (TestTheHelpers).
SAFE_CALLS = frozenset(
    {
        "type",
        "error_summary",  # services/ai_generator.py: the type and the provider's short status
        "_error_summary",
        "error_origin",  # services/ai_trend_analysis/autonomous_orchestrator.py: file, line, function
        "describe_exception",  # core/sentry.py: no text of a library's exception
        "describe_traceback",
        "documented_error_codes",  # services/integration/shopify_orders.py: documented codes only
        "_error_codes",  # services/integration/shopify_billing.py: the same
        "_status_of",  # services/integration/shopify_webhooks.py: the HTTP status
        "_http_status",  # services/ingestion/reddit_service.py: the HTTP status
        "_retry_after_seconds",  # services/hybrid_sentiment_analyzer.py: a number
        "_oauth_error_code",  # services/integration/shopify_service.py: a word that has the shape of a code
        "_push_failure_message",  # services/pricing/approval_service.py: the text of the failure's code
        "_what_failed",  # services/audit/store_scanner.py, services/prospect_audit_service.py: the types
    }
)

_MAIL = "SendResult.error is one of the fixed texts of services/notification/sendgrid_client.py"
_LOGGED_AS = "one of the store client's own texts: logged_as is set where error holds what the store said"
_CHECK = "what the check of the price found, in the client's own words"
_WHAT = "one of the fixed texts of _failure() in the same module"

# (module, function, the text as the line writes it): why it is one of this application's own.
ALLOWED = {
    ("api/v1/routes/audit_email.py", "email_audit_pdf", "result.error"): _MAIL,
    ("core/alerting.py", "send_email_alert", "result.error"): _MAIL,
    ("services/notification/email_change_notice.py", "send_email_change_notice", "result.error"): _MAIL,
    ("services/notification/email_confirmation.py", "send_confirmation_email", "result.error"): _MAIL,
    ("services/notification/password_reset_email.py", "send_password_reset_email", "result.error"): _MAIL,
    ("api/v1/routes/trend_analysis.py", "_result_does_not_fit", "', '.join(fields)"): (
        "the names of the fields of a response model, never what was in them"
    ),
    ("core/exception_handlers.py", "http_exception_handler", "exc.detail"): (
        "an HTTPException's detail is what the route chose to tell the client"
    ),
    ("services/competitor_matching/providers/base.py", "search", "result.logged_as or result.error"): (
        "one of the provider modules' own texts: logged_as is set where error is what the provider said"
    ),
    (
        "services/integration/price_push_service.py",
        "_send_price",
        "response.logged_as or response.error",
    ): _LOGGED_AS,
    (
        "services/pricing/ecommerce_push_service.py",
        "_push_to_platform",
        "response.logged_as or response.error",
    ): _LOGGED_AS,
    ("services/integration/webhook_registration.py", "register_webhooks", "r.logged_as or r.error"): _LOGGED_AS,
    ("services/integration/shopify_pricing.py", "update_price", "verification.get('error')"): _CHECK,
    ("services/integration/woocommerce_service.py", "update_price", "verification_result.get('error')"): _CHECK,
    ("services/integration/shopify_orders.py", "fetch_product_sales_data", "what"): _WHAT,
    ("services/integration/woocommerce_orders.py", "fetch_product_sales", "what"): _WHAT,
    ("services/integration/token_manager.py", "_refresh_under_lock", "result.error"): (
        "one of the OAUTH_ERROR_* codes of services/integration/shopify_service.py"
    ),
    ("services/payment/subscription_service.py", "_not_checked_yet", "verification.error"): (
        "one of the ETH_TX_* texts of services/payment/eth_service.py"
    ),
}

LINE_METHODS = frozenset({"warning", "warn", "error", "critical", "fatal", "exception", "log"})
CHAIN = frozenset({"__cause__", "__context__"})
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


class Line(NamedTuple):
    """A text that a log line of level warning or above formats."""

    module: str
    function: str
    text: str
    number: int


class Scan:
    """
    The lines of one module that format a text that may be another program's.

    Such a text is made from an exception: a name that an except block binds, that an
    isinstance(name, SomeError) test names in what it guards, or a parameter annotated as one; not
    from one of OWN_ERRORS. Or it is what another function reported: result.error,
    result["error"], result.get("error"). Whatever is made from one is a text too (f"{e}", str(e),
    e.args, helper(e), a variable or an attribute set from it anywhere in the function), except a
    comparison, SAFE_ATTRIBUTES and SAFE_CALLS.

    Not seen: a text that comes from another function by any other way (a parameter, a returned
    value, a field of another name).
    """

    def __init__(self, source: str, module: str = "<source>"):
        self.module = module
        self.tree = ast.parse(source)

    def lines(self) -> list[Line]:
        found = set()
        for name, function in self._functions():
            texts = self._texts(function)
            for node, errors in self._nodes(function):
                if _is_loud(node):
                    values = [*node.args, *(k.value for k in node.keywords if k.arg != "exc_info")]
                    for part in (part for value in values for part in _formatted(value)):
                        if self._foreign(part, errors, texts):
                            found.add(Line(self.module, name, ast.unparse(part), node.lineno))
        return sorted(found, key=lambda line: (line.number, line.text))

    def own_errors_given_a_text(self) -> list[Line]:
        """The raises of OWN_ERRORS whose arguments hold a text of an exception."""
        own = {kind.rpartition(".")[2] for kind in OWN_ERRORS} - {"ProductFetchError"}  # takes the failure itself
        found = []
        for name, function in self._functions():
            texts = self._texts(function)
            for node, errors in self._nodes(function):
                if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
                    values = [*node.exc.args, *(keyword.value for keyword in node.exc.keywords)]
                    if ast.unparse(node.exc.func).rpartition(".")[2] in own and any(
                        self._foreign(value, errors, texts) for value in values
                    ):
                        found.append(Line(self.module, name, ast.unparse(node.exc), node.lineno))
        return found

    def _functions(self):
        yield "<module>", self.tree
        for node in ast.walk(self.tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                yield node.name, node

    def _nodes(self, function):
        """(node, the names that hold a foreign exception there) for each node of the function's own body."""
        errors = frozenset()
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = function.args
            errors = frozenset(
                argument.arg
                for argument in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
                if _is_error_type(argument.annotation) and _is_foreign_type(argument.annotation)
            )
        pending = [(statement, errors) for statement in reversed(function.body)]
        while pending:
            node, errors = pending.pop()
            yield node, errors
            if isinstance(node, _SCOPES):
                continue
            if isinstance(node, ast.ExceptHandler) and node.name:
                errors = _with(errors, node.name, node.type)
            guarded = _narrowed(node.test, errors) if isinstance(node, ast.If) else errors
            body = node.body if isinstance(node, ast.If) else ()
            for child in reversed(list(ast.iter_child_nodes(node))):
                pending.append((child, guarded if child in body else errors))

    def _texts(self, function) -> set[str]:
        """The variables and attributes of the function that hold a text."""
        texts: set[str] = set()
        nodes = list(self._nodes(function))
        grew = True
        while grew:
            grew = False
            for node, errors in nodes:
                for target, value in _assignments(node):
                    if target not in texts and self._foreign(value, errors, texts):
                        texts.add(target)
                        grew = True
        return texts

    def _foreign(self, node, errors, texts) -> bool:
        """Whether the expression holds a text that may be another program's."""
        if node is None or isinstance(node, (ast.Compare, ast.Constant, ast.Lambda)):
            return False
        if isinstance(node, (ast.Name, ast.Attribute, ast.Subscript)) and ast.unparse(node) in errors | texts:
            return True
        if _is_reported_error(node):
            return True
        if isinstance(node, ast.Attribute):
            if node.attr in CHAIN:
                return True
            return node.attr not in SAFE_ATTRIBUTES and self._foreign(node.value, errors, texts)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return False
        if isinstance(node, ast.IfExp):
            return self._foreign(node.body, _narrowed(node.test, errors), texts) or self._foreign(
                node.orelse, errors, texts
            )
        parts = list(ast.iter_child_nodes(node))
        if isinstance(node, ast.Call):
            called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            if called in SAFE_CALLS:
                return False
            if called == "get":  # a table's text, whatever it was looked up by
                parts = [node.func, *node.args[1:]]
        elif isinstance(node, ast.Subscript):
            parts = [node.value]
        return any(self._foreign(part, errors, texts) for part in parts)


def _is_error_type(annotation) -> bool:
    """Whether a type, as written, is an exception's (a class whose name says so, or a union or tuple with one)."""
    written = ast.unparse(annotation) if annotation is not None else ""
    return ("Error" in written or "Exception" in written) and "type[" not in written


def _is_foreign_type(kind) -> bool:
    """Whether an except clause (or an annotation) takes an exception that is not one of OWN_ERRORS."""
    kinds = kind.elts if isinstance(kind, ast.Tuple) else [kind]
    return any(each is None or ast.unparse(each) not in OWN_ERRORS for each in kinds)


def _with(errors: frozenset, name: str, kind) -> frozenset:
    return errors | {name} if _is_foreign_type(kind) else errors - {name}


def _narrowed(test, errors: frozenset) -> frozenset:
    """The names that hold a foreign exception where `test` is true: isinstance(name, SomeError), or `and` with one."""
    for part in test.values if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) else [test]:
        if isinstance(part, ast.Call) and ast.unparse(part.func) == "isinstance" and len(part.args) == 2:
            if _is_error_type(part.args[1]):
                errors = _with(errors, ast.unparse(part.args[0]), part.args[1])
    return errors


def _is_reported_error(node) -> bool:
    """result.error, result["error"] or result.get("error"): what another function says went wrong."""
    if isinstance(node, ast.Attribute):
        return node.attr == "error"
    if isinstance(node, ast.Subscript):
        key = node.slice
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
        key = node.args[0]
    else:
        return False
    return isinstance(key, ast.Constant) and key.value == "error"


def _is_loud(node) -> bool:
    """A log call of level warning or above, or one whose level is not written out."""
    if not isinstance(node, ast.Call):
        return False
    called = ast.unparse(node.func)
    if called.startswith("getattr("):
        return "log" in called.partition(",")[0].lower()
    logger, _, method = called.rpartition(".")
    return method in LINE_METHODS and "log" in logger.lower()


def _formatted(value):
    """The expressions a log call's argument is made of: those of an f-string one by one, else the argument."""
    if isinstance(value, ast.JoinedStr):
        for part in value.values:
            if isinstance(part, ast.FormattedValue):
                yield part.value
    else:
        yield value


def _assignments(node):
    """(name or attribute, what it is set from) for each one this node sets."""
    pairs = []
    if isinstance(node, ast.Assign):
        pairs = [(target, node.value) for target in node.targets]
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
        pairs = [(node.target, node.value)]
    elif isinstance(node, (ast.For, ast.AsyncFor)):
        pairs = [(node.target, node.iter)]
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr in ("append", "add", "extend", "insert"):
            pairs = [(node.func.value, argument) for argument in node.args]
    for target, value in pairs:
        targets = target.elts if isinstance(target, (ast.Tuple, ast.List)) else [target]
        one_by_one = isinstance(value, (ast.Tuple, ast.List)) and len(value.elts) == len(targets) > 1
        for part, its_value in zip(targets, value.elts if one_by_one else [value] * len(targets), strict=True):
            yield ast.unparse(part), its_value


@functools.cache
def _found() -> tuple[tuple[Line, ...], tuple[Line, ...]]:
    """What the modules of the three folders hold: (Scan.lines, Scan.own_errors_given_a_text), read once."""
    lines, given = [], []
    for folder in FOLDERS:
        for path in sorted((BACKEND / folder).rglob("*.py")):
            scan = Scan(path.read_text(encoding="utf-8"), path.relative_to(BACKEND).as_posix())
            lines += scan.lines()
            given += scan.own_errors_given_a_text()
    return tuple(lines), tuple(given)


def _written(lines) -> str:
    return "\n".join(f"{line.module}:{line.number} ({line.function}): {line.text}" for line in lines)


# ---------------------------------------------------------------------------
# 1. The three folders
# ---------------------------------------------------------------------------


class TestTheThreeFolders:
    def test_no_warning_or_error_line_formats_an_exceptions_text(self):
        found = [line for line in _found()[0] if line[:3] not in ALLOWED]
        assert found == [], "log the exception's type (type(e).__name__) and what failed, not its text:\n" + _written(
            found
        )

    def test_the_own_errors_are_never_given_an_exceptions_text(self):
        """What makes OWN_ERRORS true: each is raised with a text of ours, or with type(e).__name__."""
        given = _found()[1]
        assert given == (), "the text of these errors is logged as it is:\n" + _written(given)

    def test_every_allowed_place_is_still_there(self):
        """An entry that no line needs any more is removed: the list stays short and true."""
        written = {line[:3] for line in _found()[0]}
        assert [place for place in ALLOWED if place not in written] == []


# ---------------------------------------------------------------------------
# 2. The scan, on small examples
# ---------------------------------------------------------------------------


def _texts_in(body: str, *, kind: str = "Exception") -> list[str]:
    """The texts the scan finds in an except block with this body."""
    block = "".join(f"            {line}\n" for line in body.splitlines())
    source = f"class C:\n    async def run(self, result, answers):\n        try:\n            pass\n        except {kind} as e:\n{block}"
    return [line.text for line in Scan(source).lines()]


class TestTheScan:
    @pytest.mark.parametrize(
        ("body", "text"),
        [
            ('logger.warning(f"failed: {e}")', "e"),
            ('logger.error(f"failed: {e!r} for {result.id}")', "e"),
            ('logger.error("failed: %s", e)', "e"),
            ('logger.exception("failed: %s", e)', "e"),
            ('logger.critical("failed: " + str(e))', "'failed: ' + str(e)"),
            ('logger.error("failed: %s" % e)', "'failed: %s' % e"),
            ('logger.error("failed: {}".format(e))', "'failed: {}'.format(e)"),
            ('logger.error("failed", error=str(e))', "str(e)"),
            ('logger.error("failed", extra={"why": repr(e)})', "{'why': repr(e)}"),
            ('logger.log(level, "failed: %s", e)', "e"),
            ('getattr(logger, level)("failed: %s", e)', "e"),
            ('logging.error(f"failed: {e.args[0]}", exc_info=True)', "e.args[0]"),
            ('self._log.warning("failed: %r", e.__cause__)', "e.__cause__"),
            ('logger.warning("failed: %s", str(e)[:200])', "str(e)[:200]"),
            ('logger.warning("failed: %s", _what_happened(e))', "_what_happened(e)"),
            ('logger.warning("failed: %s", e.response.text)', "e.response.text"),
            ('message = f"failed: {e}"\nlogger.error(message)', "message"),
            ('first, second = "failed", str(e)\nlogger.error(second)', "second"),
            ('result.why = str(e)\nlogger.error("failed: %s", result.why)', "result.why"),
            ('problems.append(str(e))\nlogger.error("failed: %s", problems)', "problems"),
            ('for problem in e.errors():\n    logger.error("failed: %s", problem)', "problem"),
            ('logger.error("failed: %s", str(e) if verbose else "")', "str(e) if verbose else ''"),
            ('logger.error("failed: %s", result.error)', "result.error"),
            ("logger.error(f\"failed: {result.get('error')}\")", "result.get('error')"),
            ("logger.error(\"failed: %s\", result['error'])", "result['error']"),
        ],
    )
    def test_finds_the_text(self, body, text):
        assert _texts_in(body) == [text]

    @pytest.mark.parametrize(
        "body",
        [
            'logger.error("failed: %s", type(e).__name__)',
            'logger.error(f"failed: {type(e).__name__} for {result.id}")',
            'logger.error("failed", error_type=type(e).__name__)',
            'logger.error("failed: %s", error_summary(e))',
            'logger.error("HTTP %s", e.response.status_code)',
            'logger.exception("failed for %s", result.id)',
            'logger.error("failed", exc_info=e)',
            'logger.error("busy: %s", "timeout" in str(e))',
            'logger.error("failed: %s", WORDS.get(str(e), "unknown"))',
            'first, second = "failed", str(e)\nlogger.error(first)',
            'logger.info("failed: %s", e)\nlogger.debug(str(e))',
            'message = str(e)\nlogger.error("failed")\nraise RuntimeError(message)',
            'why = e if isinstance(e, ProductFetchError) else type(e).__name__\nlogger.error("failed: %s", why)',
        ],
    )
    def test_leaves_types_codes_and_quieter_lines(self, body):
        assert _texts_in(body) == []

    def test_an_own_error_may_be_told_but_not_what_it_came_from(self):
        own = "safe_fetch.UnsafeUrlError"
        assert _texts_in('logger.warning("refused: %s", e)', kind=own) == []
        assert _texts_in('logger.warning("refused: %s", e.__cause__)', kind=own) == ["e.__cause__"]
        assert _texts_in('logger.warning("refused: %s", e)', kind=f"({own}, ValueError)") == ["e"]
        assert _texts_in('logger.warning("refused: %s", e)', kind="httpx.HTTPStatusError") == ["e"]

    def test_an_exception_that_no_except_block_binds(self):
        source = (
            "def told(what, error: BaseException, count: int):\n"
            '    logger.error("%s: %s (%d)", what, error, count)\n'
            "async def search(tasks):\n"
            "    for answer in await asyncio.gather(*tasks, return_exceptions=True):\n"
            "        if isinstance(answer, Exception):\n"
            '            logger.error(f"failed: {answer}")\n'
            "        else:\n"
            '            logger.warning(f"slow: {answer}")\n'
        )
        assert [(line.function, line.text, line.number) for line in Scan(source).lines()] == [
            ("told", "error", 2),
            ("search", "answer", 6),
        ]

    def test_finds_an_own_error_raised_with_an_exceptions_text(self):
        source = (
            "try:\n    pass\nexcept Exception as e:\n"
            '    raise ApprovalError(f"The push failed: {e}", "PUSH_FAILED") from e\n'
            "    raise TicketStoreError(type(e).__name__) from e\n"
        )
        assert [line.number for line in Scan(source).own_errors_given_a_text()] == [4]


# ---------------------------------------------------------------------------
# 3. The helpers in SAFE_CALLS
# ---------------------------------------------------------------------------

SECRET = "SECRET-TEXT"


def _refused_answer() -> httpx.HTTPStatusError:
    """An error with a secret in its text, its URL and the answer it is about."""
    request = httpx.Request("GET", f"https://api.example/v1?key={SECRET}")
    answer = httpx.Response(502, headers={"retry-after": SECRET}, json={"error": f"no {SECRET}"}, request=request)
    return httpx.HTTPStatusError(f"502 for {request.url}", request=request, response=answer)


class TestTheHelpers:
    @pytest.mark.parametrize(
        ("module", "helper", "told"),
        [
            ("services.ai_generator", "error_summary", "HTTPStatusError"),
            ("services.ai_trend_analysis.autonomous_orchestrator", "error_origin", " in test_tells_no_text"),
            ("core.sentry", "describe_exception", "HTTPStatusError"),
            ("core.sentry", "describe_traceback", "HTTPStatusError"),
            ("services.integration.shopify_billing", "_error_codes", "None"),
            ("services.integration.shopify_webhooks", "_status_of", " 502"),
            ("services.ingestion.reddit_service", "_http_status", "502"),
            ("services.hybrid_sentiment_analyzer", "_retry_after_seconds", "60"),
            ("services.audit.store_scanner", "_what_failed", "HTTPStatusError"),
            ("services.prospect_audit_service", "_what_failed", "HTTPStatusError"),
        ],
    )
    def test_tells_no_text(self, module, helper, told):
        try:
            raise _refused_answer()
        except httpx.HTTPStatusError as error:
            answer = str(getattr(importlib.import_module(module), helper)(error))
        assert told in answer
        assert SECRET not in answer

    @pytest.mark.parametrize(
        ("module", "helper"),
        [
            ("services.integration.shopify_orders", "documented_error_codes"),
            ("services.integration.shopify_billing", "_error_codes"),
        ],
    )
    def test_tells_shopifys_documented_codes_only(self, module, helper):
        shopify_service = importlib.import_module("services.integration.shopify_service")
        error = shopify_service.ShopifyGraphQLError(f"GraphQL error: {SECRET}", codes=("THROTTLED", SECRET))
        assert getattr(importlib.import_module(module), helper)(error) == "THROTTLED, an undocumented code"

    def test_tells_no_word_that_is_no_oauth_error_code(self):
        shopify_service = importlib.import_module("services.integration.shopify_service")
        assert shopify_service._oauth_error_code(_refused_answer().response) is None

    def test_tells_the_text_of_a_failed_pushs_code(self):
        approval_service = importlib.import_module("services.pricing.approval_service")
        assert SECRET not in approval_service._push_failure_message("PUSH_FAILED", SECRET)
        assert SECRET not in approval_service._push_failure_message(f"NOT_{SECRET}", SECRET)


# ---------------------------------------------------------------------------
# 4. Lines of real functions
# ---------------------------------------------------------------------------


@pytest.fixture
def said(caplog):
    """The messages of the lines of level warning and above, without their tracebacks."""
    caplog.set_level(logging.DEBUG)

    def lines() -> list[str]:
        found = [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING]
        assert SECRET not in "\n".join(found)
        return found

    return lines


class TestTheEventsOfOpenPages:
    """core/websocket.py and core/ws_bridge.py: a Redis error's text names the Redis host."""

    async def test_a_redis_that_cannot_be_reached(self, monkeypatch, said):
        websocket = importlib.import_module("core.websocket")
        monkeypatch.setattr(websocket, "_paused_loop", None)
        monkeypatch.setattr(websocket, "_paused_until", 0.0)
        failure = RedisConnectionError(f"Error 111 connecting to {SECRET}:6379. Connection refused.")
        monkeypatch.setattr("core.ws_bridge.publish", AsyncMock(side_effect=failure))

        await websocket._publish_best_effort({"method": "broadcast", "kwargs": {}})

        [line] = said()
        assert line.endswith(" s (ConnectionError): broadcasts are skipped for the next 30 s")

    async def test_a_client_that_cannot_be_closed(self, monkeypatch, said):
        ws_bridge = importlib.import_module("core.ws_bridge")
        client = SimpleNamespace(aclose=AsyncMock(side_effect=OSError(f"redis://{SECRET}@cache:6379")))
        monkeypatch.setattr(ws_bridge, "_publish_client", client)
        monkeypatch.setattr(ws_bridge, "_publish_client_loop", asyncio.get_running_loop())

        await ws_bridge.close_publish_client()

        assert said() == ["ws_bridge: closing the publish client failed: OSError"]

    async def test_an_event_that_does_not_fit(self, caplog, said):
        ws_bridge = importlib.import_module("core.ws_bridge")

        await ws_bridge._dispatch({"method": "broadcast", "kwargs": {SECRET: 1}})

        assert said() == ["ws_bridge: bad kwargs for method=broadcast"]
        assert caplog.records[-1].exc_info  # the traceback stays

    async def test_a_sentiment_that_cannot_be_sent(self, monkeypatch, said):
        analysis = importlib.import_module("api.v1.routes.sentiment.analysis")
        monkeypatch.setattr(analysis, "broadcast_sentiment_update", AsyncMock(side_effect=RuntimeError(SECRET)))
        read = {"score": 0.5, "label": "positive", "confidence": 0.9, "emotions": {}}

        await analysis._broadcast_sentiment_saved("product-1", "user-1", uuid4(), read, "vader")

        assert said() == ["sentiment_update event not sent for product product-1: RuntimeError"]


class TestTheDatabase:
    """SQLAlchemy's text has the statement and its parameters."""

    async def test_competitors_that_cannot_be_linked(self, monkeypatch, said):
        matching = importlib.import_module("api.v1.routes.competitors.matching")
        match = SimpleNamespace(
            url="https://shop.example/mug", price=Decimal("9"), confidence_score=0.9, merchant_domain="shop.example"
        )
        refused = SimpleNamespace(execute=AsyncMock(side_effect=_statement_refused()), rollback=AsyncMock())
        monkeypatch.setattr("db.session.async_session", lambda: contextlib.nullcontext(refused))
        await matching._auto_link_competitors(uuid4(), uuid4(), [match], 0.5)

        uncommitted = SimpleNamespace(commit=AsyncMock(side_effect=_statement_refused()), rollback=AsyncMock())
        monkeypatch.setattr("db.session.async_session", lambda: contextlib.nullcontext(uncommitted))
        await matching._auto_link_competitors(uuid4(), uuid4(), [], 0.5)

        assert said() == [
            "Failed to auto-link https://shop.example/mug: IntegrityError",
            "Failed to commit auto-linked competitors: IntegrityError",
        ]

    async def test_a_sentiment_trend_that_cannot_be_read(self, monkeypatch, said):
        analytics = importlib.import_module("api.v1.routes.analytics")
        session = SimpleNamespace(execute=AsyncMock(side_effect=_statement_refused()))

        answer = await analytics.get_sentiment_trend(None, 30, "day", session, SimpleNamespace(id="user-1"))

        assert answer.timeline == []
        assert said()[-1] == "Sentiment trend error for user user-1: IntegrityError"

    async def test_a_product_that_cannot_be_deleted(self, said, db, tables, user_id):
        """The database of these tests has no table for the outcomes, the first one a deletion clears.
        It locks the alerts, the rules and the recommendations of the product before that (BUG-925, BUG-1059)."""
        for name in (
            "alert.AlertConfiguration",
            "pricing_rule.PricingRule",
            "price_recommendation.PriceRecommendation",
        ):
            module, model = name.split(".")
            table = getattr(importlib.import_module(f"models.{module}"), model).__table__
            await (await db.connection()).run_sync(table.create)
        product = tables.Product(user_id=user_id, name="Mug", sku="M-1")
        db.add(product)
        await db.commit()
        product_id = product.id
        products = importlib.import_module("services.products.product_service").ProductService(db)

        with pytest.raises(OperationalError):
            await products.delete(product_id, user_id)

        assert said() == [
            f"Failed to delete Recommendation outcomes for product {product_id}: OperationalError",
            f"Failed to delete product {product_id}: OperationalError",
        ]


def _statement_refused() -> IntegrityError:
    return IntegrityError("INSERT INTO products (name) VALUES ($1)", (SECRET,), Exception(f"Key (name)=({SECRET})"))


class TestTheProductSearch:
    @pytest.mark.parametrize(
        ("module", "provider", "keys", "error"),
        [
            ("serpapi", "SerpAPIProvider", {"api_key": "key"}, SECRET),
            (
                "google_custom",
                "GoogleCustomSearchProvider",
                {"api_key": "key", "search_engine_id": "id"},
                {"message": SECRET},
            ),
        ],
    )
    async def test_an_answer_with_an_error(self, monkeypatch, said, module, provider, keys, error):
        client = httpx.AsyncClient
        answer = httpx.MockTransport(lambda _request: httpx.Response(200, json={"error": error}))
        monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client(transport=answer))
        schemas = importlib.import_module("services.competitor_matching.schemas")
        search = getattr(importlib.import_module(f"services.competitor_matching.providers.{module}"), provider)(**keys)

        result = await search.search(schemas.MatchSearchRequest(product_name="mug"))

        assert (result.success, result.error) == (False, "Search failed")  # what the merchant reads
        assert said() == [f"[{search.provider_name.value}] Search failed: the answer holds an error"]


class TestTheOtherServices:
    async def test_a_payment_that_cannot_be_looked_up(self, network, said):
        bsv = importlib.import_module("services.payment.bsv_service")
        service = bsv.BSVPaymentService()
        for answer in (httpx.Response(503), httpx.ConnectError(f"no route to {SECRET}")):
            network.answer("GET", f"{bsv.WHATSONCHAIN_API_URL}/tx/hash/ab12", answer)
            await service.get_transaction_status("ab12")
        await service.close()

        assert said() == [
            "HTTP error getting BSV transaction ab12: 503",
            "Error getting BSV transaction ab12: ConnectError",
        ]

    def test_a_mention_whose_score_is_no_number(self, said):
        """float() repeats what it was given."""
        trust = importlib.import_module("services.trust_scoring.service").TrustScoringService()

        assert trust.analyze_mentions_batch([{"mention_id": "m-1", "sentiment_score": SECRET}]) == []

        assert said() == ["Error analyzing mention m-1: ValueError"]

    async def test_a_post_that_no_provider_reads(self, monkeypatch):
        generator = importlib.import_module("services.ai_generator").ai_generator
        monkeypatch.setattr(generator, "is_available", lambda: True)
        monkeypatch.setattr(generator, "generate_text", AsyncMock(side_effect=[ValueError(SECRET), (SECRET, "gemini")]))
        analyzer = importlib.import_module("services.openai_sentiment").OpenAISentimentAnalyzer()

        with structlog.testing.capture_logs() as logged:
            for _ in range(2):
                assert (await analyzer.analyze("a post"))["label"] == "neutral"

        assert [line["event"] for line in logged] == [
            "AI API error: ValueError",
            "Failed to parse AI response: JSONDecodeError",
        ]


class TestTheAgentContracts:
    """schemas/agent_contracts/validation.py: nobody calls it yet, and its lines had the model's answer in them."""

    def test_an_answer_that_breaks_its_contract(self, said):
        contracts = importlib.import_module("schemas.agent_contracts")

        result = contracts.AgentValidator.validate_scout_output({"product_id": SECRET})

        assert SECRET in [error.value for error in result.errors]
        [line] = said()
        assert line == f"[Contract] scout validation failed: ValidationError with {len(result.errors)} errors"

    def test_a_check_that_fails_itself(self, said):
        contracts = importlib.import_module("schemas.agent_contracts")

        class Output(BaseModel):
            @model_validator(mode="before")
            @classmethod
            def _looks_something_up(cls, answer):
                raise LookupError(f"no {SECRET} in {answer}")

        result = contracts.AgentValidator._validate("scout", Output, {})

        assert [error.constraint for error in result.errors] == ["Unexpected error: LookupError"]
        assert said() == ["[Contract] Unexpected error validating scout: LookupError"]


SHOP = "my-store.myshopify.com"
USER_ERRORS = "Shopify refused it (userErrors)"


def _refused(field: str, **error) -> dict:
    """An answer whose mutation `field` has one userError."""
    return {"data": {field: {"userErrors": [{"message": SECRET, **error}]}}}


def _failed(code: str, message: str = SECRET) -> dict:
    """An answer with one top-level GraphQL error."""
    return {"errors": [{"message": message, "extensions": {"code": code}}]}


class TestShopifysMessages:
    """Shopify's messages are in what is returned, as before, and in no log line."""

    @pytest.fixture
    def shopify(self, network):
        """shopify(answer): the real client of a shop that answers every request with `answer`."""

        def answering(answer: dict):
            url = f"https://{SHOP}/admin/api/2025-10/graphql.json"
            network.answer("POST", url, httpx.Response(200, json=answer))
            return importlib.import_module("services.integration.shopify_service").ShopifyService()

        return answering

    @pytest_asyncio.fixture
    async def store(self, db, tables, user_id):
        """The merchant's connection to that shop."""
        row = tables.Integration(
            user_id=user_id,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url=SHOP,
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=importlib.import_module("core.encryption").encrypt_token("shpat_a_token"),
        )
        db.add(row)
        await db.commit()
        return row

    @pytest.mark.parametrize(
        ("answer", "logged"),
        [
            (
                _refused("productVariantsBulkUpdate", code="NEGATIVE_PRICE_VALUE"),
                "rejected update (NEGATIVE_PRICE_VALUE)",
            ),
            (_refused("productVariantsBulkUpdate", code="ACCESS_DENIED"), "rejected update (ACCESS_DENIED)"),
            (_refused("productVariantsBulkUpdate", code=SECRET), "rejected update (no code)"),
            (_failed("INTERNAL_SERVER_ERROR"), "ShopifyGraphQLError (INTERNAL_SERVER_ERROR)"),
            (_failed("ACCESS_DENIED", f"Access denied: {SECRET}"), "ShopifyGraphQLError (ACCESS_DENIED)"),
        ],
    )
    async def test_a_price_it_does_not_take(self, shopify, said, answer, logged):
        """What the callers log is logged_as (ALLOWED; tests/test_r3b_push_a_throttled_price_push.py runs them)."""
        schemas = importlib.import_module("services.integration.schemas")
        request = schemas.PriceUpdateRequest(external_product_id="1", external_variant_id="2", new_price=9.5)

        response = await shopify(answer).update_price(SHOP, "token", request)

        said()
        assert SECRET in response.error
        assert response.logged_as.endswith(logged)

    async def test_webhooks_it_does_not_register(self, shopify, said, db, store):
        shopify(_refused("webhookSubscriptionCreate"))
        registrations = importlib.import_module("services.integration.webhook_registration")

        results = await registrations.WebhookRegistrationService(db).register_webhooks(store.id)

        assert {result.error for result in results} == {SECRET}
        lines = said()
        for topic in ("products/create", "app/uninstalled"):
            assert f"Failed to register webhook {topic}: {USER_ERRORS}" in lines
        assert f"Shopify did not register webhook topic APP_UNINSTALLED for shop {SHOP}: {USER_ERRORS}" in lines

    async def test_a_webhook_it_does_not_delete(self, shopify, said):
        service = shopify(_refused("webhookSubscriptionDelete"))

        assert not await service.unregister_webhooks(SHOP, "token", ["11"])

        assert said()[-1] == f"Shopify webhook subscription 11 of shop {SHOP} was not deleted: {USER_ERRORS}"

    async def test_a_subscription_it_does_not_create(self, shopify, said, db, store, user_id):
        shopify(_refused("appSubscriptionCreate"))
        billing = importlib.import_module("services.integration.shopify_billing").ShopifyBillingService(db)

        response = await billing.create_subscription("starter", user_id=user_id)

        assert not response.success and SECRET in response.message
        assert said() == [f"Shopify billing error for {SHOP}: 1 userErrors in the answer"]
