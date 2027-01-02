"""
The jobs' log lines and results name an exception's type, never its text (BUG-711, 2026-12-24).

The text of a library's exception can hold SQL with its values, a store's answer or the broker's URL
with its password. The lines go to Railway and to Sentry, and a job's result stays in Redis for a day.

1. TestTheFolder reads the modules of workers/ as text (nothing is imported). An exception may be used
   there in the ways _is_safe names and in those of ALLOWED, and in no other: wherever its text would
   go, making a text of it is refused.
2. The other classes run each job that told a text before with an error that holds a secret.

The same rule for api/, core/ and services/: test_no_exception_text_in_error_lines.py.
"""

# ruff: noqa: F811

import ast
import asyncio
import importlib
from collections import Counter
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from .test_jobs_of_closed_accounts import everything, merchants  # noqa: F401  fixtures

pytestmark = pytest.mark.timeout(300)

BACKEND = Path(__file__).resolve().parents[2]
SECRET = "jane@customer.example"

# ---------------------------------------------------------------------------
# 1. The folder
# ---------------------------------------------------------------------------

# What these say of the exception they are given: its type, a number, a fixed text.
SAFE_CALLS = {
    "type",
    "isinstance",
    "exception_type_name",
    "_failure_details",
    "_failure_of",
    "_gave_no_answer",
    "_log_failure",
    "_public_failure_text",
    "_rate_limit_wait_of",
    "as_it_was_raised",
    "task_failure_event",
}

# Attributes that hold a number, an id or a word written in this application.
SAFE_ATTRIBUTES = {
    "api_name",
    "error_code",
    "error_type",
    "exc_cls_name",
    "exc_module",
    "overloaded",
    "pages_read",
    "reason",
    "retry_after",
    "retry_in",
    "status",
    "store_id",
    "why",
}

_THE_SYNCS_OWN = "a SyncError's text is the sync's own, written for the merchant"
_HEALTH_CHECK = "a fixed text of token_manager or decrypt_token"

# (function, the use): how often it is there, and why it tells nothing in a line or a result.
ALLOWED = {
    ("_apply_stuck_recommendations", "e.message"): (2, "an ApprovalError's message is written for the merchant"),
    ("_evaluate", "last_failure = exc"): (1, "kept to be raised when no alert configuration could be evaluated"),
    ("_fill_costs_from_store", "documented_error_codes(exc)"): (1, "only the codes that Shopify documents"),
    ("_fill_costs_from_store", "hasattr(exc, 'codes')"): (1, "only whether it has any"),
    ("_gave_no_answer", "exc.response"): (1, "only its HTTP status is read"),
    ("_on_signal", "self.error = error"): (1, "kept to be raised where the task was interrupted"),
    ("as_it_was_raised", "raised if raised is not None and in_its_place else exception"): (1, "the exception itself"),
    ("_orchestrate_sync_inner", "exc.__cause__"): (1, "only the HTTP status of its answer is read"),
    ("_process_pending_mentions", "{e}"): (1, "stored with the mention (raw_data), which no route returns"),
    ("_public_failure_text", "str(exc)"): (2, _THE_SYNCS_OWN),
    ("_unlink_gone", "str(refusal)"): (1, _THE_SYNCS_OWN),
    ("_refresh_benchmark_views", "str(e)"): (1, "searched for the words that ask for the other kind of refresh"),
    ("_check_all_integration_health", "exc.detail"): (1, _HEALTH_CHECK),
    ("_check_all_integration_health", "{exc}"): (1, _HEALTH_CHECK),
}


def uses(source: str) -> list[tuple[str, str]]:
    """(function, code) of each use of an exception that _is_safe does not know."""
    tree = ast.parse(source)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    found = {}
    for name, statements in _exceptions(tree):
        for node in (node for statement in statements for node in ast.walk(statement)):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id == name:
                parent = parents[node]
                if not _is_safe(parent):
                    code = f"{{{name}}}" if isinstance(parent, ast.FormattedValue) else ast.unparse(parent)
                    found[node] = _function_of(node, parents), code
    return list(found.values())


def reported(source: str) -> list[str]:
    """What the log lines repeat of what another function says went wrong: result.error."""
    return [
        ast.unparse(node)
        for call in ast.walk(ast.parse(source))
        if isinstance(call, ast.Call) and ast.unparse(call.func).startswith("logger.")
        for value in [*call.args, *(keyword.value for keyword in call.keywords)]
        for node in ast.walk(value)
        if isinstance(node, ast.expr) and ast.unparse(node).endswith((".error", "['error']", ".get('error')"))
    ]


def _exceptions(tree):
    """(name, the statements that can use it): of what an except clause binds, of a parameter that
    takes an exception, and of what a finished asyncio task ended with (task.exception())."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.name:
            yield node.name, node.body
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for argument in [*node.args.args, *node.args.kwonlyargs]:
                if argument.arg in ("error", "exc", "exception"):
                    yield argument.arg, node.body
        elif isinstance(node, ast.Assign) and ast.unparse(node.value).endswith(".exception()"):
            yield ast.unparse(node.targets[0]), tree.body


def _is_safe(parent) -> bool:
    if isinstance(parent, ast.Call):
        called = ast.unparse(parent.func)
        if called == "getattr":
            return isinstance(parent.args[1], ast.Constant) and parent.args[1].value in SAFE_ATTRIBUTES
        return called in SAFE_CALLS
    if isinstance(parent, ast.Attribute):
        return parent.attr in SAFE_ATTRIBUTES
    if isinstance(parent, ast.keyword):
        return parent.arg == "exc"  # Celery's retry(exc=...)
    return isinstance(parent, ast.Raise | ast.Compare)


def _function_of(node, parents) -> str:
    while node in parents:
        node = parents[node]
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            return node.name
    return "<module>"


CAUGHT = "def job():\n    try:\n        work()\n    except Exception as error:\n        "
TAKEN = "def job(error):\n    "


class TestTheFolder:
    SOURCES = [path.read_text(encoding="utf-8") for path in sorted((BACKEND / "workers").rglob("*.py"))]

    def test_no_text_is_made_of_an_exception(self):
        found = Counter(use for source in self.SOURCES for use in uses(source))

        assert found == {use: times for use, (times, _why) in ALLOWED.items()}

    def test_no_line_repeats_a_reported_error(self):
        assert [code for source in self.SOURCES for code in reported(source)] == []

    @pytest.mark.parametrize(
        "line",
        [
            "logger.error(f'failed: {error}')",
            "logger.warning(f'failed: {error!r}')",
            "logger.error('failed: %s', error)",
            "logger.error('failed', error=str(error))",
            "logger.info(error.args)",
            "results[view] = f'failed: {error}'",
            "results['errors'].append({'error': repr(error)})",
            "return {'error': str(error)}",
            "raise RuntimeError(error)",
            "text = format(error)",
        ],
    )
    def test_the_scan_finds(self, line):
        assert [len(uses(job + line)) for job in (CAUGHT, TAKEN)] == [1, 1]

    @pytest.mark.parametrize(
        "line",
        [
            "logger.error(f'failed: {type(error).__name__}')",
            "logger.error('failed', exc_info=True)",
            "logger.warning('failed: %s after %s s', error.api_name, error.retry_after)",
            "raise Stopped('fixed') from error",
            "raise task.retry(exc=error) from error",
        ],
    )
    def test_the_scan_lets_pass(self, line):
        assert uses(CAUGHT + line) == uses(TAKEN + line) == []

    @pytest.mark.parametrize("said", ["{answer.error}", "{answer['error']}", "{answer.get('error')}"])
    def test_the_scan_finds_a_reported_error(self, said):
        assert reported(f'logger.error(f"failed: {said}")')
        assert reported('logger.error(f"failed: {answer.result.value}")') == []


# ---------------------------------------------------------------------------
# 2. The jobs
# ---------------------------------------------------------------------------


def library_error() -> OperationalError:
    """What a failed statement raises: its text holds the statement, its values and the driver's words."""
    return OperationalError("UPDATE users SET email = ?", (SECRET,), Exception(f"no connection for {SECRET}"))


@pytest.fixture
def lines(monkeypatch):
    """lines(module) -> the warnings and errors the module logs from now on, without their tracebacks."""

    def of(module):
        said = []

        class Logger:
            def __getattr__(self, level):
                def line(message, *args, exc_info=None, **values):
                    if level in ("warning", "error", "exception"):
                        words = [message % args if args else message, *(f"{k}={v}" for k, v in values.items())]
                        said.append(" ".join(words))

                return line

        monkeypatch.setattr(module, "logger", Logger())
        return said

    return of


@pytest.fixture
def job_module(session_factory, monkeypatch):
    """job_module(name) -> a module of workers/tasks whose jobs work on the test's database."""

    def load(name):
        module = importlib.import_module(f"workers.tasks.{name}")
        monkeypatch.setattr(module, "get_task_session_maker", lambda: session_factory, raising=False)
        return module

    return load


class TestTheMentions:
    @pytest.fixture
    def jobs(self, job_module, settings, monkeypatch):
        monkeypatch.setattr(settings, "REDDIT_CLIENT_ID", "an-id")
        monkeypatch.setattr(settings, "REDDIT_CLIENT_SECRET", "a-password")
        return job_module("ingestion_tasks")

    @pytest.fixture
    def analyzer(self, monkeypatch):
        """The analyzer's answers: one with AI fails with `refusal`, one without gives scores."""
        module = importlib.import_module("services.hybrid_sentiment_analyzer")
        answers = SimpleNamespace(refusal=None, RateLimitError=module.RateLimitError)

        async def analyze(self, text, use_ai=True):
            if use_ai and answers.refusal is not None:
                limit = answers.refusal
                self.pause(limit.api_name, limit.retry_after, overloaded=limit.overloaded, used_up=limit.used_up)
                raise limit
            return SimpleNamespace(
                **{"compound": 0.2, "positive": 0.5, "negative": 0.1, "neutral": 0.4, "confidence": 0.8},
                **{"label": "positive", "sources_used": ["vader"], "individual_scores": {"vader": 0.2}},
                **{"emotions": {}, "topics": [], "is_sarcastic": False},
            )

        monkeypatch.setattr(module.HybridSentimentAnalyzer, "analyze", analyze)
        monkeypatch.setattr(module.HybridSentimentAnalyzer, "_ai_providers", lambda self: (True, False))
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: 0.0))
        return answers

    async def test_an_event_that_is_not_sent(self, jobs, merchants, db, tables, lines, monkeypatch):
        for event in ("broadcast_mention_received", "broadcast_sentiment_update"):
            monkeypatch.setattr(f"core.websocket.{event}", AsyncMock(side_effect=library_error()))
        product = await db.get(tables.Product, merchants.open.product)
        mention = tables.SocialMention(source="reddit", source_id="1", content="c", author="a")
        scores = dict.fromkeys(("compound", "positive", "negative", "neutral"), Decimal("0.1"))
        scored = jobs._ScoredRow(product.id, product.user_id, uuid4(), **scores, label="", confidence=1, topics=[])
        said = lines(jobs)

        await jobs._broadcast_new_mentions(product, [mention])
        await jobs._broadcast_sentiment_updates([scored])

        assert said == [
            f"new_mention event not sent for product {product.id}: OperationalError",
            "sentiment_update events not sent: OperationalError",
        ]

    def test_a_search_that_is_not_queued(self, jobs, lines, monkeypatch):
        monkeypatch.setattr(jobs.fetch_for_product, "apply_async", MagicMock(side_effect=library_error()))
        said = lines(jobs)

        assert jobs._queue_fetches([SimpleNamespace(id="p-1", name="Mug", keywords=None)]) == (0, 0)

        assert said == ["Failed to queue fetch for product p-1: OperationalError"]

    async def test_mentions_that_are_not_stored(self, jobs, merchants, lines, monkeypatch):
        """One statement stores them all. Its error leaves the job, and workers/celery_app.py logs its type."""
        post = MagicMock(content="c", raw_data=None, published_at=None)
        monkeypatch.setattr(jobs, "_search_reddit", AsyncMock(return_value=[post]))
        monkeypatch.setattr(jobs, "_new_mentions", AsyncMock(return_value=[post]))
        monkeypatch.setattr(jobs, "_store_mentions", AsyncMock(side_effect=library_error()))
        said = lines(jobs)

        with pytest.raises(OperationalError):
            await jobs._fetch_for_product(MagicMock(), str(merchants.open.product))

        assert said == []

    async def test_a_mention_whose_scores_are_not_saved(
        self,
        jobs,
        merchants,
        analyzer,
        db,
        tables,
        lines,
        monkeypatch,
    ):
        [mention] = (
            await db.execute(select(tables.SocialMention.id).where(tables.SocialMention.content == "open"))
        ).scalars()
        monkeypatch.setattr(AsyncSession, "commit", AsyncMock(side_effect=library_error()))
        said = lines(jobs)

        result = await jobs._process_pending_mentions(MagicMock(), batch_size=10)

        assert said == [
            f"Error processing mention {mention}: OperationalError",
            f"Could not mark mention {mention} as failed: OperationalError",
        ]
        assert result["errors"] == [{"mention_id": str(mention), "error": "OperationalError"}]

    async def test_a_rate_limit(self, jobs, merchants, analyzer, lines, monkeypatch):
        recorded = MagicMock()
        monkeypatch.setattr("services.rate_limit_manager.record_api_rate_limit", recorded)
        monkeypatch.setattr(jobs, "_broadcast_sentiment_updates", AsyncMock())
        analyzer.refusal = analyzer.RateLimitError("gemini", 60, SECRET, used_up="the day's requests")
        said = lines(jobs)

        result = await jobs._process_pending_mentions(MagicMock(), batch_size=10)

        assert said == []  # the circuit's own line says it
        recorded.assert_called_once_with("gemini", 60, "the day's requests")
        assert (result["degraded_count"], result["errors"]) == (1, [])

    async def test_a_provider_that_does_not_keep_up(self, jobs, merchants, analyzer, lines, monkeypatch):
        recorded = MagicMock()
        monkeypatch.setattr("services.rate_limit_manager.RateLimitManager.record_failure", recorded)
        monkeypatch.setattr(jobs, "_broadcast_sentiment_updates", AsyncMock())
        analyzer.refusal = analyzer.RateLimitError("gemini", 60, SECRET, overloaded=True)
        said = lines(jobs)

        await jobs._process_pending_mentions(MagicMock(), batch_size=10)

        assert said == ["gemini does not keep up: this run stopped asking it"]
        recorded.assert_called_once_with("gemini", "no answer in time, or overloaded")


class TestThePriceCheck:
    @pytest.fixture
    def jobs(self, job_module):
        return job_module("sync_verification_tasks")

    async def test_a_product_that_is_not_checked(self, jobs, merchants, lines, monkeypatch):
        monkeypatch.setattr(jobs, "_ask_for_product", AsyncMock(side_effect=library_error()))
        said = lines(jobs)

        result = await jobs._verify_all_price_syncs()

        products = {merchants.open.product, merchants.closed.product}
        assert {*said} == {f"Error checking product {product}: OperationalError" for product in products}
        assert [detail["error"] for detail in result["error_details"]] == ["OperationalError"] * 2

    @pytest.mark.parametrize("ends", ["refused by the store", "on an error"])
    async def test_a_price_that_is_not_put_right(
        self,
        jobs,
        merchants,
        db,
        tables,
        lines,
        monkeypatch,
        ends,
    ):
        schemas = importlib.import_module("services.integration.schemas")
        product, links = merchants.open.product, tables.ProductIntegrationLink
        [link] = (await db.execute(select(links.id).where(links.product_id == product))).scalars()
        mismatch = {"product_id": str(product), "link_id": str(link), "platform_price": 41.0}
        refusal = schemas.PriceUpdateResponse(
            schemas.PriceUpdateResult.UNAUTHORIZED, "1", error=f"Shopify rejected update: {SECRET}"
        )
        push = AsyncMock(side_effect=[refusal if ends == "refused by the store" else library_error()])
        monkeypatch.setattr("services.integration.shopify_service.ShopifyService.update_price", push)
        monkeypatch.setattr(jobs, "_verify_all_price_syncs", AsyncMock(return_value={"mismatches": [mismatch]}))
        monkeypatch.setattr(jobs, "_store_token", AsyncMock(return_value="token"))
        said = lines(jobs)

        result = await jobs._auto_fix_price_mismatches(dry_run=False)

        assert result["failed"] == 1 and SECRET not in str(result)
        if ends == "refused by the store":
            assert said == ["Failed to auto-fix open: unauthorized"]
        else:
            assert said == [f"Error fixing product {product}: OperationalError"]


class TestTheSync:
    @pytest.fixture
    def jobs(self, job_module):
        return job_module("sync_tasks")

    @pytest.fixture
    def store(self, merchants):
        return SimpleNamespace(id=str(merchants.open.store), owner=str(merchants.open.id))

    async def test_a_sync_that_cannot_start(self, jobs, store, lines, monkeypatch):
        monkeypatch.setattr(jobs, "_orchestrate_sync_inner", AsyncMock(side_effect=library_error()))
        said = lines(jobs)

        with pytest.raises(OperationalError):
            await jobs._orchestrate_sync(MagicMock(), store.id, store.owner)

        assert said == [
            f"sync orchestrator unhandled error — resetting sync_status integration_id={store.id} "
            f"error_type=OperationalError error={jobs.SYNC_FAILED_MESSAGE}"
        ]

    async def test_a_chunk_that_fails(self, jobs, store, lines, monkeypatch):
        monkeypatch.setattr(jobs, "_access_token", AsyncMock(side_effect=library_error()))
        said = lines(jobs)
        task = MagicMock(retry=MagicMock(return_value=RuntimeError("retried")))

        with pytest.raises(RuntimeError, match="retried"):
            await jobs._sync_chunk(task, store.id, store.owner, "cursor-2", 50)

        assert said == [f"sync_chunk failed integration_id={store.id} cursor=cursor-2 error_type=OperationalError"]

    async def test_a_sync_in_one_pass_that_fails(self, jobs, store, db, tables, merchants, lines, monkeypatch):
        handler = importlib.import_module("services.integration.handlers.product_sync_handler").ProductSyncHandler
        monkeypatch.setattr(handler, "sync_all_products", AsyncMock(side_effect=library_error()))
        integration = await db.get(tables.Integration, merchants.open.store)
        said = lines(jobs)

        result = await jobs._sync_single_pass(db, integration, store.id, store.owner)

        assert (result["success"], result["error"]) == (False, jobs.SYNC_FAILED_MESSAGE)
        assert said == [
            f"sync_integration_products (single-pass) failed integration_id={store.id} "
            f"error_type=OperationalError error={jobs.SYNC_FAILED_MESSAGE}"
        ]

    async def test_a_failure_that_is_not_recorded(self, jobs, lines, monkeypatch):
        monkeypatch.setattr(jobs, "get_task_session_maker", MagicMock(side_effect=library_error()))
        said = lines(jobs)

        jobs.SyncBaseTask()._reset_sync_status(str(uuid4()), "text")
        await jobs._close_open_sync_log(AsyncMock(execute=AsyncMock(side_effect=library_error())), str(uuid4()), False)

        assert [line.partition(" integration_id=")[0] for line in said] == [
            "SyncBaseTask: failed to reset sync_status",
            "_close_open_sync_log failed (non-fatal)",
        ]
        assert all(line.endswith(" error_type=OperationalError") for line in said)


class TestTheOtherJobs:
    @pytest.mark.parametrize(
        "error",
        [None, ConnectionRefusedError(SECRET)],
        ids=["SQLite knows no such statement", "the database is gone"],
    )
    async def test_benchmark_views_that_are_not_refreshed(self, job_module, lines, monkeypatch, error):
        jobs = job_module("benchmark_refresh_tasks")
        if error is not None:
            monkeypatch.setattr(AsyncSession, "execute", AsyncMock(side_effect=error))
        kind = type(error or library_error()).__name__
        said = lines(jobs)

        assert await jobs._refresh_benchmark_views() == dict.fromkeys(jobs.MATERIALIZED_VIEWS, f"failed: {kind}")
        assert said == [f"Failed to refresh {view}: {kind}" for view in jobs.MATERIALIZED_VIEWS]
        assert await jobs._get_view_stats() == dict.fromkeys(jobs.MATERIALIZED_VIEWS, f"error: {kind}")

    async def test_an_audit_that_is_not_made(self, job_module, merchants, lines, monkeypatch):
        jobs = job_module("audit_tasks")
        monkeypatch.setattr(jobs.RetrospectiveAuditService, "generate_audit", AsyncMock(side_effect=library_error()))
        said = lines(jobs)

        assert (await jobs._generate_weekly_audits())["errors"] == 2
        assert await jobs._generate_audit_for_user("u-1") == {"success": False, "error": "OperationalError"}

        assert {*said} == {
            f"Error generating audit for user {user}: OperationalError"
            for user in (merchants.open.id, merchants.closed.id, "u-1")
        }

    def test_an_alert_that_is_not_queued(self, job_module, monkeypatch):
        jobs = job_module("notification_tasks")
        monkeypatch.setattr(jobs.dispatch_alert_task, "delay", MagicMock(side_effect=library_error()))

        result = jobs.dispatch_bulk_alerts_task(["a-1"])

        assert (result["failed"], result["errors"]) == (1, [{"alert_id": "a-1", "error": "OperationalError"}])

    def test_a_learning_job_that_fails(self, job_module, lines):
        jobs = job_module("intelligence_tasks")
        said = lines(jobs)

        with pytest.raises(OperationalError):
            jobs._task_wrapper("a_job", MagicMock(side_effect=library_error()))

        [line] = said
        assert line.startswith("[IE] Task a_job failed after ") and line.endswith("ms: OperationalError")

    async def test_a_task_that_fails_while_it_is_cancelled(self, lines):
        event_loop = importlib.import_module("workers.event_loop")
        said = lines(event_loop)
        task = asyncio.create_task(AsyncMock(side_effect=library_error())())
        await asyncio.wait([task])

        event_loop._report_failure(task)

        assert said == ["worker event loop: a task left behind failed while being cancelled: OperationalError"]
