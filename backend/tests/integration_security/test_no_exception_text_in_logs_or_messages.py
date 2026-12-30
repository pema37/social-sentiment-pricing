"""
An exception's text stays out of logs, raised messages and returned or stored fields
(BUG-475 follow-up, R10-F, 2026-12-21).

The rule (security rules, BUG-475): log an exception's type (and safe documented codes, for
example services.ai_generator.error_summary), never its text. A message that is raised, stored
or returned is a fixed text. The text of a provider's, a store's or a driver's exception can
echo a prompt with merchant data, a store's answer, a URL with its credentials or an SQL
statement with its parameters.

Two parts:

1. The guard (TestTheGuardList): reads every module of the guard list as text (nothing is
   imported) and fails when, in an `except ... as <name>:` block, that name's text reaches a
   logger call, a raise, a return, a yield, or a keyword argument (or a stored attribute, or a
   dict key) named error, error_message, message, detail, raw_text or text. "Its text" is an
   f-string of it, %-formatting or .format() with it, str() / repr() / format() / ascii() of it,
   its .args or .message, the exception itself handed to a logger as a %-argument (logging
   formats it), and a variable assigned from any of these in the block. An exception chained to
   it (`e.__cause__`, `e.__context__`) counts as the exception. Calling a helper with the
   exception (error_summary(e), type(e).__name__, _fetch_failure_text(e)) is not text: the
   helper decides what comes out. The body of `if isinstance(<name>, <SomeError>):` is read the
   same way, with that name as the exception: asyncio.gather(..., return_exceptions=True) hands
   exceptions over as values, and a helper may take one as a parameter. Not covered: an
   exception parameter used without such a test. A traceback ends with the exception's text, so
   no module of the list logs one either: no logger.exception, no exc_info, in an except block or
   anywhere else (since 2026-12-23, when api/v1/routes/webhooks.py lost the last two).
   ALLOWED lists the few places where the text is a fixed text by design, each with its reason
   and the exact uses it allows (where the text goes and the code): any other use in the same
   block is refused.

2. What the fixes of this sweep do, observed: the raised message, and the log records (caplog)
   of each site that logged or raised the text before (they fail on the code before R10-F).
"""

from __future__ import annotations

import ast
import importlib
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from tests.integration_security.test_shopify_account_linking import (  # noqa: F401  fixtures and helpers
    app,
    people,
    signed_in,
)

BACKEND = Path(__file__).resolve().parents[2]

# This session's backend files (the R10-F brief's guard list).
GUARD_LIST = (
    "services/ai_generator.py",
    "services/ai_trend_analysis/ai_clients.py",
    "services/hybrid_sentiment_analyzer.py",
    "services/ai_support_service.py",
    "services/market_trends_service.py",
    "api/v1/routes/visual_pricing.py",
    "api/v1/routes/intelligence.py",
    "services/integration/shopify_orders.py",
    "services/integration/shopify_billing.py",
    "api/v1/routes/integrations/shopify_billing.py",
    "api/v1/routes/integrations/shopify_billing_webhooks.py",
    "api/v1/routes/integrations/oauth.py",
    "api/v1/routes/integrations/shopify_install.py",
    "api/v1/routes/integrations/shopify_gdpr.py",
    "services/integration/shop_erasure.py",  # the GDPR erasure service (R9-C)
    "services/integration/shopify_webhooks.py",
    "services/integration/shopify_service.py",
    "services/integration/sync_service.py",
    "api/v1/routes/product_sync.py",
    "api/v1/routes/diagnostic.py",
    "services/integration/shopify_products.py",
    "services/integration/woocommerce_service.py",
    "services/integration/woocommerce_orders.py",
    "services/integration/rate_limit.py",
    "services/integration/shop_integrations.py",  # the shop-rows lookup helper
    "services/integration/shopify_uninstall.py",
    "services/integration/account_closing.py",
    "services/integration/install_state.py",
    "services/market_intelligence.py",
    "services/youcom_client.py",
    "api/v1/routes/market_intelligence.py",
    "services/ai_answer.py",
    "services/price_text.py",
    "services/ai_trend_analysis/visual_analyzer.py",
    "services/competitor_scraper.py",
    "services/competitor_matching/utils.py",
    "services/competitor_matching/service.py",
    *sorted(
        path.relative_to(BACKEND).as_posix()
        for path in (BACKEND / "services" / "competitor_matching" / "providers").glob("*.py")
    ),
    "services/products/import_service.py",
    "api/v1/routes/webhooks.py",
)

_FIXED_SAFE_FETCH = (
    "core.safe_fetch errors: str(error) is a fixed sentence written in core/safe_fetch.py and may be "
    "logged, stored or shown (SafeFetchError's docstring)."
)
_TYPE_OF_THE_FAILURE = (
    "ProductFetchError's own text is the type of the failure it is given, never the failure's text "
    "(TestProductFetchError)."
)
_FIXED_PRODUCT_LIST = (
    "_UnusableProductListError is raised only with the module's ERROR_* constants, which the sync "
    "compares against (R8-G)."
)

# (module, function, the type caught, or narrowed to by isinstance, as written) ->
#     (why that text is a fixed text, the uses allowed: {(where it goes, its code as ast.unparse
#     writes its first line, at most 140 characters)}).
# Only those uses are allowed: another use of the text in the same block is refused.
ALLOWED = {
    ("services/integration/shopify_orders.py", "fetch_product_sales_data", "_NoTotalError"): (
        "_NoTotalError is the module's own; every raise builds its message from fixed words and counts, "
        "never from Shopify's answer, and the message exists to be logged (its docstring).",
        {
            (
                "log",
                "logger.warning('fetch_product_sales_data for shop=%s product=%s: %s; no total is returned', "
                "shop_domain, external_product_id, stop)",
            ),
        },
    ),
    ("services/integration/woocommerce_orders.py", "fetch_product_sales", "_NoTotalError"): (
        "shopify_orders._NoTotalError: every raise builds its message from fixed words and counts.",
        {
            (
                "log",
                "logger.warning('WooCommerce sales of product %s: %s; no total is returned', "
                "external_product_id, stop)",
            ),
        },
    ),
    ("services/integration/shopify_products.py", "fetch_products", "_UnusableProductListError"): (
        _FIXED_PRODUCT_LIST,
        {
            ("log", "logger.warning('fetch_products for shop=%s: %s', shop_domain, e)"),
            ("return", "return ProductSyncResult(success=False, error=str(e))"),
            ("field", "ProductSyncResult(success=False, error=str(e))"),
        },
    ),
    ("services/integration/shopify_products.py", "_fetch_failure_text", "_UnusableProductListError"): (
        _FIXED_PRODUCT_LIST,
        {("return", "return str(exc)")},
    ),
    ("services/integration/shopify_products.py", "_cursor_page_failure", "_UnusableProductListError"): (
        _FIXED_PRODUCT_LIST,
        {("return", "return (error.UNUSABLE_ANSWER, str(exc))")},
    ),
    (
        "services/integration/shopify_products.py",
        "fetch_single_product",
        "(httpx.HTTPStatusError, httpx.RequestError, ValueError)",
    ): (_TYPE_OF_THE_FAILURE, {("raise", "raise ProductFetchError(exc) from exc")}),
    (
        "services/integration/woocommerce_service.py",
        "fetch_single_product",
        "(httpx.HTTPStatusError, httpx.RequestError, *_UNEXPECTED_ANSWER)",
    ): (_TYPE_OF_THE_FAILURE, {("raise", "raise ProductFetchError(exc) from exc")}),
    ("services/integration/sync_service.py", "run_sync", "Exception"): (
        "message is str(e) only when e is the sync's own SyncError, whose texts are fixed texts written for "
        "the merchant; every other exception gets SYNC_FAILED_MESSAGE and is logged by type (R8-G).",
        {("raise", "raise SyncError(message) from e")},
    ),
    ("services/competitor_scraper.py", "scrape_price", "ScrapeError"): (
        "ScrapeError is raised only with the module's fixed messages (HOST_UNRESOLVED, URL_REFUSED, ...; "
        "its docstring: never remote text).",
        {
            ("return", "return ScrapeResult(success=False, error=str(e))"),
            ("field", "ScrapeResult(success=False, error=str(e))"),
        },
    ),
    ("services/competitor_scraper.py", "_fetch_page", "safe_fetch.ResponseRefusedError"): (
        _FIXED_SAFE_FETCH,
        {("log", "logger.warning('Scraped page refused (%s): %s; %r', e.category, e, url[:200])")},
    ),
    ("services/competitor_matching/providers/duckduckgo.py", "_search", "safe_fetch.SafeFetchError"): (
        _FIXED_SAFE_FETCH,
        {
            ("log", "logger.warning('DuckDuckGo request refused: %s', e)"),
            (
                "return",
                "return ProviderResult(provider=self.provider_name, success=False, error=f'Request refused: {e}')",
            ),
            ("field", "ProviderResult(provider=self.provider_name, success=False, error=f'Request refused: {e}')"),
        },
    ),
}


def _allowed(use) -> bool:
    where, function, caught, _line, sink, code = use
    _reason, uses = ALLOWED.get((where, function, caught), ("", set()))
    return (sink, code) in uses


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------

LOG_METHODS = frozenset({"debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "log"})
FIELD_NAMES = frozenset({"error", "error_message", "message", "detail", "raw_text", "text"})
TEXT_ATTRIBUTES = frozenset({"args", "message"})
TEXT_CALLS = frozenset({"str", "repr", "format", "ascii"})
CHAIN_ATTRIBUTES = frozenset({"__cause__", "__context__"})
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _block(nodes):
    """Every node of these statements, not those of functions or classes defined in them."""
    pending = list(nodes)
    while pending:
        node = pending.pop()
        yield node
        if not isinstance(node, _SCOPES):
            pending.extend(ast.iter_child_nodes(node))


def _is_exception(node, exceptions) -> bool:
    """The caught exception (or an alias of it), or an exception chained to it."""
    if isinstance(node, ast.Attribute) and node.attr in CHAIN_ATTRIBUTES:
        return _is_exception(node.value, exceptions)
    return isinstance(node, ast.Name) and node.id in exceptions


def _carries_text(node, exceptions, texts) -> bool:
    """Whether the expression holds the text of one of `exceptions` (see the module docstring)."""
    if node is None:
        return False
    if isinstance(node, ast.Name):
        return node.id in texts
    if isinstance(node, ast.FormattedValue):
        return _is_exception(node.value, exceptions) or _carries_text(node.value, exceptions, texts)
    if isinstance(node, ast.Attribute):
        if _is_exception(node.value, exceptions):
            return node.attr in TEXT_ATTRIBUTES
        return _carries_text(node.value, exceptions, texts)
    if isinstance(node, ast.Call):
        func = node.func
        arguments = [*node.args, *(keyword.value for keyword in node.keywords)]
        if isinstance(func, ast.Name) and func.id in TEXT_CALLS:
            if any(_is_exception(argument, exceptions) for argument in node.args):
                return True
        if isinstance(func, ast.Attribute) and func.attr == "format":
            if any(_is_exception(argument, exceptions) for argument in arguments):
                return True
        return any(_carries_text(part, exceptions, texts) for part in [func, *arguments])
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        right = node.right
        values = right.elts if isinstance(right, ast.Tuple) else [right]
        if any(_is_exception(value, exceptions) for value in values):
            return True
    return any(_carries_text(child, exceptions, texts) for child in ast.iter_child_nodes(node))


def _reaches(node, exceptions, texts) -> bool:
    """The text, or the exception itself where it is turned into text (a field, a new exception)."""
    return _is_exception(node, exceptions) or _carries_text(node, exceptions, texts)


def _names_of(name: str, body: list[ast.stmt]) -> tuple[set[str], set[str]]:
    """The exception's names (the bound one and its aliases) and the variables holding its text."""
    exceptions, texts = {name}, set()
    grew = True
    while grew:
        grew = False
        for node in _block(body):
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign, ast.NamedExpr)) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            alias = _is_exception(value, exceptions)
            text = _carries_text(value, exceptions, texts)
            for target in targets:
                for name in (n.id for n in ast.walk(target) if isinstance(n, ast.Name)):
                    if alias and name not in exceptions:
                        exceptions.add(name)
                        grew = True
                    if text and name not in texts:
                        texts.add(name)
                        grew = True
    return exceptions, texts


def _log_call(node) -> str | None:
    """'logger' for a logging call (logger.warning(...), log.error(...)), 'helper' for a module's
    own logging helper (self._log_debug(...), _log_failure(...)), None for anything else."""
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    if isinstance(func, ast.Attribute) and name in LOG_METHODS and "log" in ast.unparse(func.value).lower():
        return "logger"
    if name.startswith(("_log_", "log_")):
        return "helper"
    return None


def _sink(node, exceptions, texts) -> str | None:
    """Where the text goes at this node, if it goes anywhere the rule forbids."""
    kind = _log_call(node)
    if kind is not None:
        arguments = [*node.args, *(k.value for k in node.keywords if k.arg != "exc_info")]
        if any(_carries_text(argument, exceptions, texts) for argument in arguments):
            return "log"
        # logging %-formats its arguments: logger.warning("failed: %s", e) logs the text.
        if kind == "logger" and any(_is_exception(argument, exceptions) for argument in node.args):
            return "log"
    if isinstance(node, ast.Raise) and node.exc is not None:
        if _carries_text(node.exc, exceptions, texts):
            return "raise"
        if isinstance(node.exc, ast.Call) and any(_is_exception(a, exceptions) for a in node.exc.args):
            return "raise"  # raise RuntimeError(e): the new exception's text is e's
    if isinstance(node, ast.Return) and _carries_text(node.value, exceptions, texts):
        return "return"
    if isinstance(node, (ast.Yield, ast.YieldFrom)) and _carries_text(node.value, exceptions, texts):
        return "yield"
    if isinstance(node, ast.Call) and any(
        keyword.arg in FIELD_NAMES and _reaches(keyword.value, exceptions, texts) for keyword in node.keywords
    ):
        return "field"
    if isinstance(node, ast.Dict) and any(
        isinstance(key, ast.Constant) and key.value in FIELD_NAMES and _reaches(value, exceptions, texts)
        for key, value in zip(node.keys, node.values, strict=True)
    ):
        return "field"
    if isinstance(node, ast.Assign) and _reaches(node.value, exceptions, texts):
        for target in node.targets:
            if isinstance(target, ast.Attribute) and target.attr in FIELD_NAMES:
                return "stored"
            if (
                isinstance(target, ast.Subscript)
                and isinstance(target.slice, ast.Constant)
                and target.slice.value in FIELD_NAMES
            ):
                return "stored"
    return None


def _narrowed_exception(node) -> tuple[str, str] | None:
    """(name, types) of `if isinstance(name, SomeError):` (or a tuple holding one): in its body,
    that name is an exception (asyncio.gather(..., return_exceptions=True), an exception
    parameter). A type counts when its name ends with Exception or Error."""
    if not (isinstance(node, ast.If) and isinstance(node.test, ast.Call)):
        return None
    test = node.test
    if not (
        isinstance(test.func, ast.Name)
        and test.func.id == "isinstance"
        and len(test.args) == 2
        and isinstance(test.args[0], ast.Name)
    ):
        return None
    types = test.args[1].elts if isinstance(test.args[1], ast.Tuple) else [test.args[1]]
    if not any(ast.unparse(kind).endswith(("Exception", "Error")) for kind in types):
        return None
    return test.args[0].id, ast.unparse(test.args[1])


def _exception_blocks(tree: ast.AST, function: str = "<module>"):
    """(enclosing function name, the exception's name, its type as written, the statements) of
    every except block that binds a name and of every `if isinstance(name, SomeError):` body."""
    for child in ast.iter_child_nodes(tree):
        inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
        if isinstance(child, ast.ExceptHandler) and child.name:
            yield function, child.name, ast.unparse(child.type) if child.type is not None else "", child.body
        narrowed = _narrowed_exception(child)
        if narrowed is not None:
            yield function, *narrowed, child.body
        yield from _exception_blocks(child, inner)


def exception_text_uses(source: str, where: str = "<source>") -> list[tuple[str, str, str, int, str, str]]:
    """(where, function, the type caught or narrowed to, line, sink, code) of every place the rule forbids."""
    found = set()
    for function, name, caught, body in _exception_blocks(ast.parse(source)):
        exceptions, texts = _names_of(name, body)
        for node in _block(body):
            sink = _sink(node, exceptions, texts)
            if sink is not None:
                found.add((where, function, caught, node.lineno, sink, ast.unparse(node).splitlines()[0][:140]))
    return sorted(found, key=lambda use: use[3])


def traceback_logs(source: str) -> list[tuple[int, str]]:
    """(line, code) of every logging call that writes a traceback: logger.exception(...), or any
    logging method with an exc_info that is not the constant False or None."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if _log_call(node) != "logger":
            continue
        exc_info = [keyword.value for keyword in node.keywords if keyword.arg == "exc_info"]
        off = [isinstance(value, ast.Constant) and not value.value for value in exc_info]
        if (node.func.attr == "exception" and not any(off)) or not all(off):
            found.append((node.lineno, ast.unparse(node).splitlines()[0][:140]))
    return sorted(found)


def _guard_list_uses():
    uses = []
    for path in GUARD_LIST:
        uses += exception_text_uses((BACKEND / path).read_text(encoding="utf-8"), path)
    return uses


# ---------------------------------------------------------------------------
# 1. The guard
# ---------------------------------------------------------------------------


class TestTheGuardList:
    def test_every_module_of_the_guard_list_exists(self):
        assert [path for path in GUARD_LIST if not (BACKEND / path).is_file()] == []

    def test_no_exception_text_reaches_a_log_a_raise_a_return_or_a_field(self):
        refused = [use for use in _guard_list_uses() if not _allowed(use)]
        assert refused == [], "exception text reaches a log, a raise, a return, a yield or a field:\n" + "\n".join(
            f"{where}:{line} ({function}, {caught}): {sink}: {code}"
            for where, function, caught, line, sink, code in refused
        )

    def test_no_traceback_is_logged(self):
        logged = [
            f"{path}:{line}: {code}"
            for path in GUARD_LIST
            for line, code in traceback_logs((BACKEND / path).read_text(encoding="utf-8"))
        ]
        assert logged == [], "a traceback ends with the exception's text; log type(e).__name__:\n" + "\n".join(logged)

    def test_every_allowed_place_is_still_there(self):
        """An entry (or a use of one) no code needs any more is removed, so the list stays short and true."""
        used = {
            (where, function, caught, sink, code) for where, function, caught, _line, sink, code in _guard_list_uses()
        }
        allowed = [(*entry, sink, code) for entry, (_reason, uses) in ALLOWED.items() for sink, code in uses]
        assert [use for use in allowed if use not in used] == []

    def test_every_allowed_place_says_why(self):
        assert all(len(reason) > 40 and uses for reason, uses in ALLOWED.values())

    def test_an_allowed_block_allows_only_its_listed_uses(self):
        """The run_sync entry allows its one raise, not a new log line of the same except block."""
        path = "services/integration/sync_service.py"
        source = (BACKEND / path).read_text(encoding="utf-8")
        [(name, body)] = [
            (name, body)
            for function, name, caught, body in _exception_blocks(ast.parse(source))
            if (function, caught) == ("run_sync", "Exception")
            and any(ast.unparse(node) == "raise SyncError(message) from e" for node in body)
        ]
        first = body[0]
        lines = source.splitlines(keepends=True)
        lines.insert(first.lineno - 1, " " * first.col_offset + f'logger.error("Sync failed: %s", {name})\n')

        refused = [use for use in exception_text_uses("".join(lines), path) if not _allowed(use)]

        assert [(use[1], use[4], use[5]) for use in refused] == [
            ("run_sync", "log", f"logger.error('Sync failed: %s', {name})")
        ]


class TestProductFetchError:
    """Two places of ALLOWED rest on this."""

    @pytest.mark.parametrize(
        ("failure", "text"),
        [
            (
                httpx.HTTPStatusError(
                    "500 for https://shop.example/a-key",
                    request=httpx.Request("GET", "https://shop.example/a-key"),
                    response=httpx.Response(500, text="the store's answer"),
                ),
                "HTTPStatusError",
            ),
            (httpx.ConnectError("https://shop.example/a-key"), "ConnectError"),
            (ValueError("the store's answer"), "ValueError"),
        ],
        ids=lambda value: value if isinstance(value, str) else "",
    )
    def test_its_text_is_the_type_of_the_failure(self, failure, text):
        errors = importlib.import_module("services.integration.exceptions")

        assert str(errors.ProductFetchError(failure)) == text


# ---------------------------------------------------------------------------
# The check, on small examples
# ---------------------------------------------------------------------------


def _sinks_of(body: str) -> list[str]:
    source = "def f():\n    try:\n        pass\n    except Exception as e:\n" + "".join(
        f"        {line}\n" for line in body.splitlines()
    )
    return [use[4] for use in exception_text_uses(source)]


class TestTheCheck:
    @pytest.mark.parametrize(
        ("body", "sink"),
        [
            ('logger.warning(f"failed: {e}")', "log"),
            ('logger.warning(f"failed: {e!r}")', "log"),
            ('logger.warning("failed: %s", e)', "log"),
            ('logger.warning("failed: %r", e.__cause__)', "log"),
            ('logger.error("failed: " + str(e))', "log"),
            ('logger.error("failed: {}".format(e))', "log"),
            ('logger.error("failed: %s" % e)', "log"),
            ('logger.error("failed: %s, %s" % (1, e))', "log"),
            ("logger.info(repr(e))", "log"),
            ("logger.info(e.args)", "log"),
            ("log.info(e.message)", "log"),
            ("self.logger.debug(e)", "log"),
            ('self._log_debug(f"failed: {e}")', "log"),
            ('raise ValueError(f"failed: {e!s}") from e', "raise"),
            ("raise RuntimeError(e)", "raise"),
            ("raise RuntimeError(str(e)) from None", "raise"),
            ('return {"ok": False, "reason": str(e)}', "return"),
            ('yield f"data: {e}"', "yield"),
            ("result = Result(error=e)", "field"),
            ("result = Result(error_message=str(e))", "field"),
            ('result = Result(detail=f"{e}")', "field"),
            ("result = Result(raw_text=e.args[0])", "field"),
            ('payload = {"message": repr(e)}', "field"),
            ("row.error_message = str(e)", "stored"),
            ('state["text"] = e', "stored"),
            ("message = str(e)\nlogger.error(message)", "log"),
            ("err = e\nlogger.error('x %s', err)", "log"),
            ("text = f'{e}'\nraise SyncError(text) from e", "raise"),
        ],
    )
    def test_finds_the_text(self, body, sink):
        assert sink in _sinks_of(body)

    @pytest.mark.parametrize(
        "body",
        [
            'logger.warning("failed: %s", type(e).__name__)',
            'logger.warning(f"failed: {type(e).__name__}")',
            'logger.error("failed: %s", error_summary(e))',
            'logger.warning("status %s", e.response.status_code)',
            'logger.warning("failed", exc_info=e)',
            'raise ValueError("Failed to generate description") from e',
            "raise",
            "return Result(error=FIXED_TEXT)",
            "return Result(error=_fetch_failure_text(e))",
            "_log_failure(what, shop, e)",
            "message = SYNC_FAILED\nlogger.error(message)",
        ],
    )
    def test_leaves_types_codes_helpers_and_fixed_texts(self, body):
        assert _sinks_of(body) == []

    @pytest.mark.parametrize(
        ("code", "found"),
        [
            ("logger.exception('failed')", True),
            ("self.logger.exception('failed %s', shop)", True),
            ("logger.error('failed', exc_info=True)", True),
            ("logger.warning('failed', exc_info=e)", True),
            ("logger.log(40, 'failed', exc_info=flag)", True),
            ("logger.exception('failed', exc_info=False)", False),
            ("logger.error('failed', exc_info=False)", False),
            ("logger.error('failed', exc_info=None)", False),
            ("logger.error('failed: %s', type(e).__name__)", False),
            ("future.exception()", False),
        ],
    )
    def test_finds_a_logged_traceback(self, code, found):
        assert [line for line, _code in traceback_logs(f"def f(e, flag, shop):\n    {code}\n")] == (
            [2] if found else []
        )

    def test_an_except_block_that_binds_no_name_is_not_read(self):
        source = "try:\n    pass\nexcept Exception:\n    logger.exception('failed')\n"
        assert exception_text_uses(source) == []

    def test_a_use_names_its_function_and_the_type_caught(self):
        source = (
            "class C:\n    async def run(self):\n        try:\n            pass\n"
            "        except safe_fetch.SafeFetchError as e:\n            logger.warning('%s', e)\n"
        )
        [(_where, function, caught, line, sink, _code)] = exception_text_uses(source)
        assert (function, caught, line, sink) == ("run", "safe_fetch.SafeFetchError", 6, "log")

    def test_an_exception_handed_over_as_a_value(self):
        """asyncio.gather(..., return_exceptions=True): no except block, the same text."""
        source = (
            "async def search(tasks):\n"
            "    for result in await asyncio.gather(*tasks, return_exceptions=True):\n"
            "        if isinstance(result, Exception):\n"
            "            logger.error(f'failed: {result}')\n"
            "            yield Result(error=str(result))\n"
            "        elif isinstance(result, (KeyError, OSError)):\n"
            "            raise RuntimeError(result)\n"
        )
        uses = [(function, caught, sink) for _w, function, caught, _l, sink, _c in exception_text_uses(source)]
        assert sorted(uses) == [
            ("search", "(KeyError, OSError)", "raise"),
            ("search", "Exception", "field"),
            ("search", "Exception", "log"),
            ("search", "Exception", "yield"),
        ]

    @pytest.mark.parametrize(
        "test",
        ["isinstance(result, dict)", "isinstance(result, Exception) and ok", "isinstance(result.value, Exception)"],
    )
    def test_other_isinstance_tests_are_not_read(self, test):
        source = f"def f(result):\n    if {test}:\n        logger.error(f'failed: {{result}}')\n"
        assert exception_text_uses(source) == []

    def test_a_narrowed_exception_logged_by_type_is_left(self):
        source = (
            "def f(result):\n    if isinstance(result, Exception):\n"
            "        logger.error('failed: %s', type(result).__name__)\n"
            "        return Result(error=SEARCH_FAILED)\n"
        )
        assert exception_text_uses(source) == []


# ---------------------------------------------------------------------------
# 2. The fixes, observed
# ---------------------------------------------------------------------------

SECRET = "SECRET-EXCEPTION-TEXT"


class _ProviderError(Exception):
    """An SDK error whose message echoes the request."""


class TestAIGenerator:
    @pytest.fixture
    def svc(self):
        module = importlib.import_module("services.ai_generator")
        svc = module.AIGeneratorService.__new__(module.AIGeneratorService)
        svc.gemini_client = MagicMock()
        svc._using_new_api = True
        svc.gemini_model_name = module.GEMINI_MODEL
        svc.openai_client = None
        svc.openai_model = module.OPENAI_MODEL
        return svc

    async def test_a_failed_description_raises_a_fixed_text(self, svc, caplog):
        svc._generate = AsyncMock(side_effect=_ProviderError(f"the model echoed {SECRET}"))

        with caplog.at_level(logging.DEBUG), pytest.raises(ValueError) as raised:
            await svc.generate_product_description(name="Widget")

        assert str(raised.value) == "AI generation failed"
        assert isinstance(raised.value.__cause__, _ProviderError)  # still chained, for the caller's types
        assert SECRET not in caplog.text
        assert "AI generation failed: _ProviderError" in caplog.text

    async def test_an_answer_that_is_not_json_keeps_its_text(self, svc):
        svc._generate = AsyncMock(return_value=("not json", "gemini"))

        with pytest.raises(ValueError, match=r"^Failed to generate description$"):
            await svc.generate_product_description(name="Widget")


class TestHybridSentimentAnalyzer:
    @pytest.fixture
    def module(self):
        return importlib.import_module("services.hybrid_sentiment_analyzer")

    def bare(self, module, *, vader=None, trust=None):
        svc = module.HybridSentimentAnalyzer.__new__(module.HybridSentimentAnalyzer)
        svc.vader = vader
        svc.trust_service = trust
        return svc

    def test_a_trust_service_that_cannot_start(self, module, monkeypatch, caplog):
        trust_scoring = importlib.import_module("services.trust_scoring")

        def broken():
            raise _ProviderError(f"could not load {SECRET}")

        monkeypatch.setattr(trust_scoring, "get_trust_scoring_service", broken)

        with caplog.at_level(logging.DEBUG):
            svc = module.HybridSentimentAnalyzer()

        assert svc.trust_service is None
        assert "Trust scoring initialization failed: _ProviderError" in caplog.text
        assert SECRET not in caplog.text

    async def test_a_failed_vader_score(self, module, caplog):
        svc = self.bare(module, vader=MagicMock())
        svc._analyze_vader = MagicMock(side_effect=_ProviderError(f"cannot score {SECRET}"))

        with caplog.at_level(logging.DEBUG):
            result = await svc.analyze("a post", use_ai=False)

        assert result.sources_used == []
        assert "VADER analysis failed: _ProviderError" in caplog.text
        assert SECRET not in caplog.text

    async def test_a_failed_trust_score(self, module, caplog):
        trust = MagicMock()
        trust.score_author.side_effect = _ProviderError(f"author {SECRET}")
        svc = self.bare(module, trust=trust)

        with caplog.at_level(logging.DEBUG):
            result = await svc.analyze("a post", use_ai=False, author_id="author-1")

        assert "trust_scoring" not in result.sources_used
        assert "Trust scoring failed: _ProviderError" in caplog.text
        assert SECRET not in caplog.text

    async def test_a_mention_that_cannot_be_analysed_and_a_failed_campaign_check(self, module, caplog):
        trust = MagicMock()
        trust.detect_campaign.side_effect = _ProviderError(f"campaign {SECRET}")
        svc = self.bare(module, trust=trust)
        svc.analyze = AsyncMock(side_effect=_ProviderError(f"mention {SECRET}"))
        mentions = [{"content": f"post {n}", "author_id": f"a{n}"} for n in range(10)]

        with caplog.at_level(logging.DEBUG):
            result = await svc.analyze_with_trust(mentions, use_ai=False)

        assert result["mentions"] == []
        assert "Error analyzing mention: _ProviderError" in caplog.text
        assert "Campaign detection failed: _ProviderError" in caplog.text
        assert SECRET not in caplog.text


class TestMarketTrends:
    async def test_no_provider_answered(self, monkeypatch, caplog):
        generator = importlib.import_module("services.ai_generator")
        service = importlib.import_module("services.market_trends_service")
        stand_in = SimpleNamespace(
            is_available=lambda: True,
            generate_text=AsyncMock(side_effect=ValueError(f"All AI services failed: {SECRET}")),
        )
        monkeypatch.setattr(generator, "ai_generator", stand_in)

        with caplog.at_level(logging.DEBUG):
            result = await service.MarketTrendsService().get_trends()

        assert result["trends"] == []
        assert "Market Trends: no AI provider answered: ValueError" in caplog.text
        assert SECRET not in caplog.text


class TestShopifyTokenCheck:
    SHOP = "my-store.myshopify.com"

    async def test_a_graphql_error_is_logged_by_type(self, network, caplog):
        service = importlib.import_module("services.integration.shopify_service")
        url = f"https://{self.SHOP}/admin/api/{service.ShopifyService.API_VERSION}/graphql.json"
        network.answer("POST", url, httpx.Response(200, json={"errors": [{"message": f"Shopify says {SECRET}"}]}))

        with caplog.at_level(logging.DEBUG), pytest.raises(ValueError) as raised:
            await service.ShopifyService().validate_token_or_raise(self.SHOP, "shpat_token", integration_id="i-1")

        assert isinstance(raised.value, service.ShopifyGraphQLError)  # raised again, as before
        assert f"validate_token_or_raise: GraphQL error for store={self.SHOP}: ShopifyGraphQLError" in caplog.text
        assert SECRET not in caplog.text


async def _broken_registration(_service, _integration_id):
    raise _ProviderError(f"registration answer {SECRET}")


class TestWebhookRegistrationAfterAConnection:
    async def test_the_shopify_callback(self, app, routes, people, monkeypatch, caplog):  # noqa: F811
        monkeypatch.setattr(routes.oauth.WebhookRegistrationService, "register_webhooks", _broken_registration)
        state = await app.start(people.merchant)

        with caplog.at_level(logging.DEBUG):
            response = await app.complete(state=state, headers=signed_in(people.merchant))

        assert response.status_code == 302, response.text
        assert "Auto webhook registration failed: _ProviderError" in caplog.text
        assert SECRET not in caplog.text

    async def test_woocommerce_connect(self, make_app, routes, network, session_factory, user_id, monkeypatch, caplog):
        network.resolve("shop.example")
        network.answer("GET", "https://shop.example/wp-json/wc/v3/products?per_page=1", httpx.Response(200, json=[]))
        network.answer("POST", "https://shop.example/wp-json/wc/v3/products/batch", httpx.Response(200, json=[]))
        monkeypatch.setattr(routes.oauth.WebhookRegistrationService, "register_webhooks", _broken_registration)
        client = make_app(routes.oauth, session=session_factory, user=SimpleNamespace(id=user_id))
        body = {
            "store_url": "https://shop.example",
            "consumer_key": "ck_0123456789",
            "consumer_secret": "cs_0123456789",
        }

        with caplog.at_level(logging.DEBUG):
            response = await client.post("/api/v1/integrations/woocommerce/connect", json=body)

        assert response.status_code == 200, response.text
        assert "Auto webhook registration failed: _ProviderError" in caplog.text
        assert SECRET not in caplog.text


class TestCompetitorPages:
    async def test_a_failed_fetch_logs_the_causes_type(self, monkeypatch, caplog):
        safe_fetch = importlib.import_module("core.safe_fetch")
        scraper = importlib.import_module("services.competitor_scraper")

        async def fails(*_args, **_kwargs):
            try:
                raise OSError(f"connect to {SECRET} failed")
            except OSError as cause:
                raise safe_fetch.FetchFailedError("the request to the remote host failed") from cause

        monkeypatch.setattr(safe_fetch, "fetch", fails)

        with caplog.at_level(logging.DEBUG), pytest.raises(scraper.ScrapeError) as raised:
            await scraper.CompetitorScraperService(timeout=5.0, max_retries=1)._fetch_page(
                "https://shop.example/product", {}
            )

        assert str(raised.value) == scraper.CONNECTION_FAILED
        assert "Fetch attempt 1 failed (OSError)" in caplog.text
        assert SECRET not in caplog.text

    def test_a_duckduckgo_link_that_cannot_be_read(self, monkeypatch, caplog):
        duckduckgo = importlib.import_module("services.competitor_matching.providers.duckduckgo")

        def unreadable(_query):
            raise ValueError(f"cannot read {SECRET}")

        monkeypatch.setattr(duckduckgo, "parse_qs", unreadable)

        with caplog.at_level(logging.DEBUG):
            assert duckduckgo.DuckDuckGoProvider()._extract_real_url("//duckduckgo.com/l/?uddg=x") is None

        assert "Failed to parse DDG URL: ValueError" in caplog.text
        assert SECRET not in caplog.text

    async def test_an_unexpected_scrape_failure_is_logged_without_a_traceback(self, caplog):
        scraper = importlib.import_module("services.competitor_scraper")
        svc = scraper.CompetitorScraperService()
        svc._fetch_page = AsyncMock(side_effect=RuntimeError(f"parser choked on {SECRET}"))
        product = SimpleNamespace(competitor_product_url="https://shop.example/product", current_price=None)

        with caplog.at_level(logging.DEBUG):
            result = await svc.scrape_price(product, SimpleNamespace(scraping_config={}))

        assert (result.success, result.error) == (False, scraper.UNEXPECTED)
        assert "Scraping error for 'https://shop.example/product': RuntimeError" in caplog.text
        assert [record for record in caplog.records if record.exc_info] == []
        assert SECRET not in caplog.text

    async def test_a_provider_that_raises_outside_its_own_try(self, caplog):
        """asyncio.gather(..., return_exceptions=True) hands the exception over; its error goes into
        providers_failed, which the matching route returns and the page shows ("Errors: ...")."""
        matching = importlib.import_module("services.competitor_matching.service")
        base = importlib.import_module("services.competitor_matching.providers.base")
        schemas = importlib.import_module("services.competitor_matching.schemas")
        svc = matching.CompetitorMatchingService.__new__(matching.CompetitorMatchingService)
        provider = MagicMock()
        provider.provider_name = schemas.SearchProvider.DUCKDUCKGO
        provider.search = AsyncMock(side_effect=_ProviderError(f"the search API said {SECRET}"))
        request = schemas.MatchSearchRequest(product_name="Widget")

        with caplog.at_level(logging.DEBUG):
            [result] = await svc._search_all_providers(request, [provider])
            response = svc._aggregate_results([result], request)

        assert (result.success, result.error) == (False, base.SEARCH_FAILED)
        assert response.providers_failed == [f"duckduckgo: {base.SEARCH_FAILED}"]
        assert "Provider duckduckgo failed: _ProviderError" in caplog.text
        assert SECRET not in caplog.text


class TestWooCommercePriceCheck:
    async def test_a_failed_read_back_is_logged_without_a_traceback(self, caplog):
        woocommerce = importlib.import_module("services.integration.woocommerce_service")
        svc = woocommerce.WooCommerceService()
        svc.fetch_single_product = AsyncMock(side_effect=RuntimeError(f"the store answered {SECRET}"))

        with caplog.at_level(logging.DEBUG):
            result = await svc._verify_price_update("https://shop.example", "ck_key|cs_secret", "42", None, 19.99)

        assert result == {"success": False, "actual_price": None, "error": "Verification error"}
        assert "Could not verify the price update for product 42: the check failed (RuntimeError)" in caplog.text
        assert [record for record in caplog.records if record.exc_info] == []
        assert SECRET not in caplog.text
