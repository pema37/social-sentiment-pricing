"""
Realtime WebSocket events from the price-apply and alert call sites.

  * ApprovalService.apply_price() and auto_approve_and_apply() send one price_update on
    the "prices" channel, scoped to the recommendation's owner, after the commit, and
    only when the platform push succeeded; its change_percent, and the PriceHistory
    row's, is the change from the price replaced to the new one (since 2026-12-10: the
    recommendation's own figure was computed against the price of the day it was made);
  * a batch of auto-approvals waits out a hung Redis once, not once per recommendation:
    core.websocket skips publishing for a while after a publish that stalled;
  * AlertGenerator._create_and_dispatch() sends one new_alert on the "alerts" channel,
    scoped to the alert's owner, once the alert is committed, and none when it is
    suppressed or (since 2026-12-16, BUG-390) no active configuration matches it;
  * a publish that fails, a helper that raises, or a publish that hangs never fails or
    holds up the operation.

core.websocket._publish_best_effort is replaced to capture the envelopes (or
core.ws_bridge.publish, to make Redis fail or hang): nothing leaves the process.
"""

import asyncio
import importlib
import json
import sys
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
import services.notification.alert_generator as alert_generator
from models.alert import Alert, AlertChannel, AlertSeverity, AlertType
from models.price_recommendation import RecommendationStatus
from services.pricing import approval_service, price_events
from services.pricing.approval_service import ApprovalError, ApprovalService

pytestmark = pytest.mark.timeout(60)


@pytest.fixture(scope="module", autouse=True)
def unload_modules_imported_by_tests():
    """Once this file has run, unload the core/services modules its tests imported.

    They were imported under conftest's mocked core.config (core.ws_bridge, the push and
    outcome services); left in sys.modules, those copies would reach the next test file.
    """
    loaded_before = set(sys.modules)
    yield
    for name in set(sys.modules) - loaded_before:
        if name.partition(".")[0] not in ("core", "services"):
            continue
        module = sys.modules.pop(name)
        parent_name, _, attribute = name.rpartition(".")
        if getattr(sys.modules.get(parent_name), attribute, None) is module:
            delattr(sys.modules[parent_name], attribute)


def capture_envelopes(log):
    """Replace core.websocket._publish_best_effort: append each envelope to `log`."""

    async def publish(envelope):
        log.append(envelope)

    return patch.object(importlib.import_module("core.websocket"), "_publish_best_effort", publish)


def failing_redis():
    return patch("core.ws_bridge.publish", AsyncMock(side_effect=ConnectionError("Redis is down")))


def hanging_redis():
    """A core.ws_bridge.publish that never returns, like a Redis that stopped answering."""

    async def publish(envelope):
        await asyncio.Event().wait()

    return patch("core.ws_bridge.publish", publish)


def assert_json_safe(envelope):
    assert json.loads(json.dumps(envelope)) == envelope


# =====================================================================
# Price applied
# =====================================================================

METHODS = ["apply_price", "auto_approve_and_apply"]


def push_service(success=True):
    """EcommercePushService whose push_price() succeeds or fails."""
    result = (
        {"success": True, "platform": "shopify"}
        if success
        else {"success": False, "error": "Shopify said no", "error_code": "PLATFORM_PUSH_FAILED"}
    )
    instance = MagicMock()
    instance.push_price = AsyncMock(return_value=result)
    return patch("services.pricing.ecommerce_push_service.EcommercePushService", MagicMock(return_value=instance))


def recommendation_ready_for(method):
    """A recommendation `method` can apply, its product, and the service on a mocked AsyncSession."""
    rec = MagicMock()
    rec.id, rec.user_id, rec.product_id = uuid4(), uuid4(), uuid4()
    rec.recommended_price = Decimal("29.49")
    rec.change_percent = Decimal("-7.84")
    rec.status = RecommendationStatus.APPROVED if method == "apply_price" else RecommendationStatus.PENDING
    rec.valid_until = datetime.now(UTC) + timedelta(hours=1)

    product = MagicMock()
    product.id = rec.product_id
    product.current_price = Decimal("32.00")

    db = AsyncMock()
    db.add = MagicMock()
    db.get = AsyncMock(return_value=product)

    service = ApprovalService(db)
    service._get_recommendation = AsyncMock(return_value=rec)
    service._check_daily_limit = AsyncMock(return_value=(True, "OK"))
    stub_apply_checks(service)
    return rec, db, service


def mark_applied_in_memory(recommendation, claimed_at, platform, *, reviewed=False, reviewed_by=None):
    """What ApprovalService._mark_applied's conditional UPDATE writes, written on the mock
    recommendation instead (a mock session runs no UPDATE)."""
    recommendation.status = RecommendationStatus.APPLIED
    recommendation.applied_at = datetime.now(UTC)
    recommendation.applied_to_platform = platform[:50] if platform else None
    return True


def stub_apply_checks(service):
    """Stub the apply steps that run SQL of their own (2026-12-11): the automatic checks,
    the min/max bounds check, the claim and (round 2b) the conditional APPLIED write. A mock
    session cannot answer them; they run on a real database in
    tests/test_price_apply_guards.py, tests/integration/test_price_apply_idempotency.py and
    tests/test_r2b_apply_claims.py."""
    service._automatic_apply_refusal = AsyncMock(return_value=None)
    service._check_bounds = AsyncMock()
    service._claim = AsyncMock(return_value=datetime(2026, 12, 11, 12, 0, tzinfo=UTC))
    service._mark_applied = AsyncMock(side_effect=mark_applied_in_memory)


@pytest.fixture
def outcome_service(mock_core_config):
    """OutcomeService as _record_decision() imports it (the push service module is imported for real too)."""
    importlib.import_module("services.pricing.ecommerce_push_service")
    importlib.import_module("services.pricing.outcome_service")
    instance = MagicMock()
    instance.record_merchant_decision = AsyncMock()
    with patch("services.pricing.outcome_service.OutcomeService", MagicMock(return_value=instance)):
        yield instance


@pytest.mark.usefixtures("outcome_service")
class TestPriceApplied:
    @pytest.mark.parametrize("method", METHODS)
    async def test_sends_one_price_update_to_the_owner_after_the_commit(self, method, outcome_service):
        rec, db, service = recommendation_ready_for(method)
        sent, commits_when_published = [], []

        async def publish(envelope):
            commits_when_published.append(db.commit.await_count)
            sent.append(envelope)

        with patch.object(importlib.import_module("core.websocket"), "_publish_best_effort", publish), push_service():
            result = await getattr(service, method)(rec.id, rec.user_id)

        assert result.status == RecommendationStatus.APPLIED
        assert sent == [
            {
                "method": "broadcast",
                "kwargs": {
                    "channel": "prices",
                    "message": {
                        "type": "price_update",
                        "product_id": str(rec.product_id),
                        "data": {
                            "current_price": 29.49,
                            "previous_price": 32.0,
                            "change_percent": -7.84,
                            "recommendation_id": str(rec.id),
                        },
                    },
                    "user_id": str(rec.user_id),
                },
            }
        ]
        assert_json_safe(sent[0])
        assert commits_when_published == [1]
        outcome_service.record_merchant_decision.assert_awaited_once()

    @pytest.mark.parametrize("method", METHODS)
    async def test_a_failed_platform_push_sends_nothing(self, method):
        rec, _db, service = recommendation_ready_for(method)
        sent = []

        with capture_envelopes(sent), push_service(success=False), pytest.raises(ApprovalError):
            await getattr(service, method)(rec.id, rec.user_id)

        assert sent == []

    @pytest.mark.parametrize("method", METHODS)
    async def test_a_failing_redis_does_not_fail_the_apply(self, method, outcome_service):
        rec, db, service = recommendation_ready_for(method)

        with failing_redis() as publish, push_service():
            result = await getattr(service, method)(rec.id, rec.user_id)

        publish.assert_awaited_once()
        assert result.status == RecommendationStatus.APPLIED
        db.commit.assert_awaited_once()
        outcome_service.record_merchant_decision.assert_awaited_once()

    @pytest.mark.parametrize("method", METHODS)
    async def test_a_broadcast_helper_that_raises_does_not_fail_the_apply(self, method, outcome_service):
        rec, _db, service = recommendation_ready_for(method)
        helper = AsyncMock(side_effect=RuntimeError("boom"))

        # services.pricing.price_events imports the helper when it sends the event.
        with patch.object(importlib.import_module("core.websocket"), "broadcast_price_update", helper), push_service():
            result = await getattr(service, method)(rec.id, rec.user_id)

        helper.assert_awaited_once()
        assert result.status == RecommendationStatus.APPLIED
        outcome_service.record_merchant_decision.assert_awaited_once()

    async def test_a_hung_redis_holds_the_apply_up_for_the_bound_at_most(self, outcome_service):
        rec, _db, service = recommendation_ready_for("apply_price")

        with patch.object(price_events, "_BROADCAST_TIMEOUT_SECONDS", 0.05), hanging_redis(), push_service():
            started = time.monotonic()
            result = await service.apply_price(rec.id, rec.user_id)
            elapsed = time.monotonic() - started

        assert result.status == RecommendationStatus.APPLIED
        assert elapsed < 1.0
        outcome_service.record_merchant_decision.assert_awaited_once()

    @pytest.mark.parametrize("method", METHODS)
    async def test_the_change_reported_is_the_change_from_the_price_replaced(self, method, outcome_service):
        rec, db, service = recommendation_ready_for(method)
        # The recommendation was made at 32.00 (-7.84 %); the price has been 25.00 since.
        db.get.return_value.current_price = Decimal("25.00")
        sent = []

        with capture_envelopes(sent), push_service():
            await getattr(service, method)(rec.id, rec.user_id)

        assert sent[0]["kwargs"]["message"]["data"] == {
            "current_price": 29.49,
            "previous_price": 25.0,
            "change_percent": 17.96,
            "recommendation_id": str(rec.id),
        }
        [history] = [
            call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], approval_service.PriceHistory)
        ]
        assert (history.old_price, history.new_price, history.change_percent) == (
            Decimal("25.00"),
            Decimal("29.49"),
            Decimal("17.96"),
        )

    @pytest.mark.parametrize("method", METHODS)
    async def test_with_no_price_to_compare_with_the_history_row_keeps_the_recommendations_change(
        self, method, outcome_service
    ):
        rec, db, service = recommendation_ready_for(method)
        db.get.return_value.current_price = Decimal("0.00")  # e.g. a product imported without a price
        sent = []

        with capture_envelopes(sent), push_service():
            await getattr(service, method)(rec.id, rec.user_id)

        data = sent[0]["kwargs"]["message"]["data"]
        assert (data["previous_price"], data["change_percent"]) == (0.0, None)  # no percentage of zero
        [history] = [
            call.args[0] for call in db.add.call_args_list if isinstance(call.args[0], approval_service.PriceHistory)
        ]
        # price_history.change_percent is NOT NULL: the recommendation's figure, as before
        assert history.change_percent == Decimal("-7.84")

    async def test_a_hung_redis_holds_a_batch_of_auto_approvals_up_once(self, outcome_service, monkeypatch):
        """core.websocket skips publishing for a while after a publish that stalled: with
        the real cap (1 s), three auto-applied recommendations wait it out once, not three times."""
        monkeypatch.setattr(importlib.import_module("core.websocket"), "_paused_loop", None, raising=False)
        user_id = uuid4()
        recommendations, products = {}, {}
        for _ in range(3):
            rec = MagicMock()
            rec.id, rec.user_id, rec.product_id = uuid4(), user_id, uuid4()
            rec.recommended_price, rec.change_percent = Decimal("29.49"), Decimal("-7.84")
            rec.confidence_score = Decimal("0.90")
            rec.status = RecommendationStatus.PENDING
            rec.valid_until = datetime.now(UTC) + timedelta(hours=1)
            recommendations[rec.id] = rec
            products[rec.product_id] = MagicMock(id=rec.product_id, current_price=Decimal("32.00"))

        db = AsyncMock()
        db.add = MagicMock()
        db.get = AsyncMock(side_effect=lambda model, key, **kw: recommendations.get(key) or products.get(key))
        pending = MagicMock()
        pending.scalars.return_value.all.return_value = list(recommendations.values())
        db.execute = AsyncMock(return_value=pending)
        service = ApprovalService(db)
        service._get_user_settings = AsyncMock(
            return_value=MagicMock(
                auto_approve_enabled=True,
                auto_approve_min_confidence=Decimal("0.70"),
                auto_approve_max_increase=Decimal("5.00"),
                auto_approve_max_decrease=Decimal("10.00"),
            )
        )
        service._check_daily_limit = AsyncMock(return_value=(True, "OK"))
        stub_apply_checks(service)
        attempts = []

        async def publish(envelope):
            attempts.append(envelope)
            await asyncio.Event().wait()

        with patch("core.ws_bridge.publish", publish), push_service():
            started = time.monotonic()
            applied = await service.process_auto_approvals(user_id)
            elapsed = time.monotonic() - started

        assert [rec.id for rec in applied] == list(recommendations)
        assert len(attempts) == 1  # the next two were skipped: Redis had just stalled
        assert elapsed < 1.6  # one wait of the 1 s cap, not three


# =====================================================================
# Alert created
# =====================================================================

CREATED_AT = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)
EMAIL_CONFIG = {"channels": [AlertChannel.EMAIL]}


@pytest.fixture
def real_alert_model():
    """tests/test_alert_generator.py imports alert_generator with models.alert replaced, and the
    copy it leaves behind would build a MagicMock: build real Alert rows whichever copy is loaded."""
    with patch.object(alert_generator, "Alert", Alert):
        yield


def make_generator(config=None):
    """
    AlertGenerator on a mocked AsyncSession whose refresh() fills created_at like the database.

    `config` is the active configuration the alert matches; an in-app one by default (since
    2026-12-16, BUG-390, no alert is made without one).
    """
    session = AsyncMock()
    session.add = MagicMock()

    async def refresh(alert):
        alert.created_at = CREATED_AT

    session.refresh = AsyncMock(side_effect=refresh)
    generator = alert_generator.AlertGenerator(session=session, use_celery=False)
    if config is None:
        config = MagicMock(id=uuid4(), channels=[AlertChannel.IN_APP], last_triggered_at=None)
    generator._find_matching_config = AsyncMock(return_value=config)
    generator._check_limits = AsyncMock(return_value=True)
    generator._dispatch_alert = AsyncMock()
    return generator


async def create_alert(generator, user_id, product_id):
    return await generator._create_and_dispatch(
        user_id=user_id,
        alert_type=AlertType.PRICE_APPLIED,
        severity=AlertSeverity.MEDIUM,
        title="Price Decreased for Widget",
        message="Price was automatically decreased from $32.00 to $29.49 (-7.8%).",
        alert_data={"old_price": 32.0, "new_price": 29.49},
        product_id=product_id,
    )


@pytest.mark.usefixtures("real_alert_model")
class TestAlertCreated:
    async def test_sends_one_new_alert_to_the_owner_after_the_commit(self):
        user_id, product_id = uuid4(), uuid4()
        generator = make_generator()
        sent, commits_when_published = [], []

        async def publish(envelope):
            commits_when_published.append(generator.session.commit.await_count)
            sent.append(envelope)

        with patch.object(importlib.import_module("core.websocket"), "_publish_best_effort", publish):
            alert = await create_alert(generator, user_id, product_id)

        assert isinstance(alert, Alert)
        assert sent == [
            {
                "method": "broadcast",
                "kwargs": {
                    "channel": "alerts",
                    "message": {
                        "type": "new_alert",
                        "data": {
                            "id": str(alert.id),
                            "alert_type": "price_applied",
                            "severity": "medium",
                            "title": "Price Decreased for Widget",
                            "message": "Price was automatically decreased from $32.00 to $29.49 (-7.8%).",
                            "product_id": str(product_id),
                            "created_at": "2026-12-10T09:30:00+00:00",
                        },
                    },
                    "user_id": str(user_id),
                },
            }
        ]
        assert_json_safe(sent[0])
        assert commits_when_published == [1]

    async def test_an_alert_without_a_product_sends_a_null_product_id(self):
        sent = []

        with capture_envelopes(sent):
            await create_alert(make_generator(), uuid4(), None)

        assert sent[0]["kwargs"]["message"]["data"]["product_id"] is None

    async def test_a_suppressed_alert_sends_nothing(self):
        generator = make_generator(MagicMock(id=uuid4(), **EMAIL_CONFIG))
        generator._check_limits = AsyncMock(return_value=False)
        sent = []

        with capture_envelopes(sent):
            assert await create_alert(generator, uuid4(), uuid4()) is None

        assert sent == []

    async def test_without_an_active_configuration_nothing_is_made_or_sent(self):
        """BUG-390 (2026-12-16): alerts are opt-in."""
        generator = make_generator()
        generator._find_matching_config = AsyncMock(return_value=None)
        sent = []

        with capture_envelopes(sent):
            assert await create_alert(generator, uuid4(), uuid4()) is None

        assert sent == []
        generator.session.commit.assert_not_awaited()
        generator._dispatch_alert.assert_not_awaited()

    async def test_a_failing_redis_does_not_stop_the_alert_or_its_dispatch(self):
        config = MagicMock(id=uuid4(), **EMAIL_CONFIG)
        generator = make_generator(config)

        with failing_redis() as publish:
            alert = await create_alert(generator, uuid4(), uuid4())

        publish.assert_awaited_once()
        assert isinstance(alert, Alert)
        generator._dispatch_alert.assert_awaited_once_with(alert, config)

    async def test_a_hung_redis_holds_the_alert_up_for_the_bound_at_most(self):
        config = MagicMock(id=uuid4(), **EMAIL_CONFIG)
        generator = make_generator(config)

        with patch.object(alert_generator, "_BROADCAST_TIMEOUT_SECONDS", 0.05), hanging_redis():
            started = time.monotonic()
            alert = await create_alert(generator, uuid4(), uuid4())
            elapsed = time.monotonic() - started

        assert isinstance(alert, Alert)
        assert elapsed < 1.0
        generator._dispatch_alert.assert_awaited_once_with(alert, config)
