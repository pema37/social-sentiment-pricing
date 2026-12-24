"""
BUG-319 / review E4 (2026-12-16): the Intelligence Environment is off for every merchant.

RecommendationService._try_ie_recommendation ran the IE for every rule-based recommendation of
every merchant: it built a new orchestrator and its components (create_ie_orchestrator, whose
imports load the bandit, the experiment manager, the strategies, the calibrator and the context
injector), ran IEOrchestrator.generate_recommendation (the scoring engine) in a thread with
asyncio.to_thread, and logged a WARNING when the orchestrator raised, which it does for every
product (BUG-319: ScoringEngineResult has no .get), on every recommendation of the hourly run.

The IE now runs only for a merchant whose id is in services/scoring/ie_flags.IE_ENABLED_MERCHANTS,
which is empty. For any other merchant _try_ie_recommendation returns None at once: no import, no
orchestrator, no thread, no log; the rule's price is used, as it was whenever the IE failed. An
allowlisted merchant still reaches the code of before.

The services are imported afresh on the real settings (as tests/test_r3b_confidence_generation.py);
the database session is a stand-in that is never used. Nothing leaves the process.
"""

from __future__ import annotations

import builtins
import contextlib
import importlib
import logging
import sys
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

# ---------------------------------------------------------------------------
# The services, freshly imported on the real settings
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: everything is loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: everything is loaded on the real core.logging."""


# Everything first-party except models.*: a SQLModel table can be defined only once per process.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module")
def app():
    """The recommendation service on freshly imported modules (other test files' copies may hold
    their stand-ins); the copies that were loaded before are put back afterwards."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        yield SimpleNamespace(
            recommendations=importlib.import_module("services.pricing.recommendation_service"),
            ie=importlib.import_module("services.scoring.ie_orchestrator"),
            MarketSignals=importlib.import_module("services.pricing.rule_evaluator").MarketSignals,
        )
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


@pytest.fixture
def allow(monkeypatch):
    """allow(*merchant_ids): the merchants the IE runs for in this test (IE_ENABLED_MERCHANTS)."""

    def set_allowlist(*merchant_ids):
        flags = importlib.import_module("services.scoring.ie_flags")
        monkeypatch.setattr(flags, "IE_ENABLED_MERCHANTS", frozenset(str(merchant_id) for merchant_id in merchant_ids))

    return set_allowlist


@pytest.fixture
def logged():
    """The records (INFO and worse) the recommendation service logs during the test."""
    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = _Collect(level=logging.INFO)
    logger = logging.getLogger("services.pricing.recommendation_service")
    before = (logger.level, logger.disabled)
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.disabled = False
    yield records
    logger.removeHandler(handler)
    logger.setLevel(before[0])
    logger.disabled = before[1]


@contextlib.contextmanager
def imports_recorded():
    """The names of the modules the code in the block imports (each import statement it runs)."""
    names: list[str] = []
    real_import = builtins.__import__

    def recording_import(name, *args, **kwargs):
        names.append(name)
        return real_import(name, *args, **kwargs)

    with patch.object(builtins, "__import__", recording_import):
        yield names


def a_product(merchant_id: UUID) -> SimpleNamespace:
    """A product of `merchant_id` at 50.00, as _try_ie_recommendation reads one."""
    return SimpleNamespace(
        id=uuid4(), user_id=merchant_id, current_price=Decimal("50.00"), cost=None, category="serums"
    )


def a_service(app):
    """RecommendationService on a session stand-in (the IE layer never reads it)."""
    return app.recommendations.RecommendationService(MagicMock())


def an_ie_result(app, status: str = "success"):
    """An IERecommendation-shaped result of the orchestrator."""
    return SimpleNamespace(
        status=app.ie.IEStatus(status),
        current_price=50.0,
        suggested_price=51.0,
        calibrated_confidence=0.6,
        total_duration_ms=3,
        timestamp=datetime.now(UTC),
    )


# ---------------------------------------------------------------------------
# The switch
# ---------------------------------------------------------------------------


def test_the_intelligence_environment_is_off_for_every_merchant(app):
    flags = importlib.import_module("services.scoring.ie_flags")

    assert flags.IE_ENABLED_MERCHANTS == frozenset()
    assert flags.ie_enabled_for(uuid4()) is False


def test_a_merchant_is_named_by_the_text_of_their_user_id(app, monkeypatch):
    flags = importlib.import_module("services.scoring.ie_flags")
    merchant_id = uuid4()
    monkeypatch.setattr(flags, "IE_ENABLED_MERCHANTS", frozenset({str(merchant_id)}))

    assert flags.ie_enabled_for(merchant_id) is True
    assert flags.ie_enabled_for(str(merchant_id)) is True
    assert flags.ie_enabled_for(uuid4()) is False
    assert flags.ie_enabled_for(None) is False


# ---------------------------------------------------------------------------
# A merchant outside the allowlist: nothing of the IE
# ---------------------------------------------------------------------------


async def test_outside_the_allowlist_no_orchestrator_is_built_and_no_thread_started(app, logged):
    """The default: the allowlist is empty."""
    service = a_service(app)
    factory = MagicMock(name="create_ie_orchestrator")
    to_thread = AsyncMock(name="asyncio.to_thread")

    with (
        patch.object(app.recommendations, "create_ie_orchestrator", factory),
        patch.object(app.recommendations, "asyncio", SimpleNamespace(to_thread=to_thread)),
    ):
        result = await service._try_ie_recommendation(a_product(uuid4()), app.MarketSignals(), rule=None)

    assert result is None
    assert factory.call_count == 0, "an orchestrator was built"
    assert to_thread.await_count == 0, "the scoring engine was run in a thread"
    assert logged == []


async def test_outside_the_allowlist_nothing_of_the_ie_is_imported(app, logged):
    """The real factory: its imports (the bandit, the experiment manager, the strategies, the
    calibrator, the context injector) are not run, nor is anything else."""
    service = a_service(app)
    to_thread = AsyncMock(name="asyncio.to_thread")

    with (
        patch.object(app.recommendations, "asyncio", SimpleNamespace(to_thread=to_thread)),
        imports_recorded() as imported,
    ):
        result = await service._try_ie_recommendation(a_product(uuid4()), app.MarketSignals(), rule=None)

    assert result is None
    assert imported == [], f"imported: {imported}"
    assert to_thread.await_count == 0
    assert logged == []


async def test_another_merchant_in_the_allowlist_does_not_open_it_for_this_one(app, allow, logged):
    allow(uuid4())
    service = a_service(app)
    factory = MagicMock(name="create_ie_orchestrator")

    with patch.object(app.recommendations, "create_ie_orchestrator", factory):
        result = await service._try_ie_recommendation(a_product(uuid4()), app.MarketSignals(), rule=None)

    assert result is None
    assert factory.call_count == 0
    assert logged == []


# ---------------------------------------------------------------------------
# An allowlisted merchant: the code of before
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["success", "partial"])
async def test_an_allowlisted_merchant_is_given_a_usable_ie_result(app, allow, status):
    merchant_id = uuid4()
    allow(merchant_id)
    service = a_service(app)
    ie_result = an_ie_result(app, status)
    contexts = []

    def generate_recommendation(product_context):
        contexts.append(product_context)
        return ie_result

    factory = MagicMock(name="create_ie_orchestrator")
    factory.return_value.generate_recommendation = generate_recommendation
    product = a_product(merchant_id)

    with patch.object(app.recommendations, "create_ie_orchestrator", factory):
        result = await service._try_ie_recommendation(product, app.MarketSignals(), rule=None)

    assert result is ie_result
    assert factory.call_count == 1
    (context,) = contexts
    assert (context["product_id"], context["merchant_id"], context["current_price"]) == (
        str(product.id),
        str(merchant_id),
        50.0,
    )


@pytest.mark.parametrize("status", ["fallback", "error"])
async def test_an_allowlisted_merchant_falls_back_on_an_unusable_ie_result(app, allow, status):
    merchant_id = uuid4()
    allow(merchant_id)
    service = a_service(app)
    factory = MagicMock(name="create_ie_orchestrator")
    factory.return_value.generate_recommendation.return_value = an_ie_result(app, status)

    with patch.object(app.recommendations, "create_ie_orchestrator", factory):
        result = await service._try_ie_recommendation(a_product(merchant_id), app.MarketSignals(), rule=None)

    assert result is None
    assert factory.return_value.generate_recommendation.call_count == 1


async def test_an_allowlisted_merchant_reaches_the_real_orchestrator_as_before(app, allow, logged):
    """The real factory and orchestrator, run in a thread: it raises for every product (BUG-319),
    the WARNING of before is logged and the rule's price is used (None)."""
    merchant_id = uuid4()
    allow(merchant_id)
    service = a_service(app)
    product = a_product(merchant_id)

    with imports_recorded() as imported:
        result = await service._try_ie_recommendation(product, app.MarketSignals(), rule=None)

    assert result is None
    assert "services.scoring.experimentation.bandit" in imported
    warnings = [record.getMessage() for record in logged if record.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].startswith(f"IE orchestrator failed for product {product.id}")
