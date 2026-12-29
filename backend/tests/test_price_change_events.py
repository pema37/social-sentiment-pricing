"""
price_update events for committed price changes (services/pricing/price_events.py, 2026-12-10).

  * price_change_percent: the change from the old price to the new one in percent, rounded
    half up to two decimals; None when there is no percentage (no old price, or zero);
  * emit_price_changed sends one price_update to the owner's dashboards, its change_percent
    computed from the two prices it reports, and nothing when the price did not change;
    it never raises and gives up after its cap;
  * PricePushService.push_price_to_platform sends it once the pushed price is committed
    to the product, and not when the store refused the price or the price is the same.
    (ApprovalService, ProductService.update and PriceSyncService.sync_product_price are
    covered in tests/test_realtime_price_and_alert_events.py, tests/test_product_service.py
    and tests/test_price_sync_service.py.)

core.websocket._publish_best_effort is replaced to capture the envelopes: nothing leaves
the process.
"""

import asyncio
import importlib
import sys
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from services.pricing import price_events
from services.pricing.price_events import emit_price_changed, price_change_percent

pytestmark = pytest.mark.timeout(60)


@pytest.fixture(scope="module", autouse=True)
def unload_modules_imported_by_tests():
    """Once this file has run, unload the core/services modules its tests imported (under
    conftest's mocked core.config), so that the next test file does not get those copies."""
    loaded_before = set(sys.modules)
    yield
    for name in set(sys.modules) - loaded_before:
        if name.partition(".")[0] not in ("core", "services"):
            continue
        module = sys.modules.pop(name)
        parent_name, _, attribute = name.rpartition(".")
        if getattr(sys.modules.get(parent_name), attribute, None) is module:
            delattr(sys.modules[parent_name], attribute)


@pytest.fixture
def sent():
    """The envelopes the broadcast helpers hand to the Redis bridge."""
    envelopes = []

    async def publish(envelope):
        envelopes.append(envelope)

    with patch.object(importlib.import_module("core.websocket"), "_publish_best_effort", publish):
        yield envelopes


def price_update(product_id, user_id, data):
    return {
        "method": "broadcast",
        "kwargs": {
            "channel": "prices",
            "message": {"type": "price_update", "product_id": str(product_id), "data": data},
            "user_id": str(user_id),
        },
    }


# =====================================================================
# price_change_percent
# =====================================================================


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (Decimal("32.00"), Decimal("29.49"), Decimal("-7.84")),
        (Decimal("25.00"), Decimal("29.49"), Decimal("17.96")),
        (Decimal("40.00"), Decimal("39.20"), Decimal("-2.00")),
        (25, 29.49, Decimal("17.96")),  # a float price is taken at its shortest text, not its binary value
        ("8.00", "8.01", Decimal("0.13")),  # 0.125 rounds half up
        (Decimal("8.00"), Decimal("7.99"), Decimal("-0.13")),  # -0.125 rounds half away from zero
        (Decimal("10.00"), Decimal("10.00"), Decimal("0.00")),
    ],
)
def test_the_change_is_rounded_half_up_to_two_decimals(old, new, expected):
    assert price_change_percent(old, new) == expected


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (None, Decimal("10")),
        (Decimal("0"), Decimal("10")),
        (Decimal("10"), None),
        (float("nan"), Decimal("10")),
        ("not a price", Decimal("10")),
        (True, Decimal("10")),
    ],
)
def test_there_is_no_percentage_without_two_prices_and_an_old_one_above_zero(old, new):
    assert price_change_percent(old, new) is None


# =====================================================================
# emit_price_changed
# =====================================================================


async def test_sends_one_price_update_to_the_owner(sent):
    product_id, user_id, rec_id = uuid4(), uuid4(), uuid4()

    await emit_price_changed(product_id, user_id, Decimal("25.00"), Decimal("29.49"), recommendation_id=rec_id)

    assert sent == [
        price_update(
            product_id,
            user_id,
            {
                "current_price": 29.49,
                "previous_price": 25.0,
                "change_percent": 17.96,
                "recommendation_id": str(rec_id),
            },
        )
    ]


async def test_a_change_that_is_not_a_recommendation_has_no_recommendation_id(sent):
    product_id, user_id = uuid4(), uuid4()

    await emit_price_changed(product_id, user_id, 19.99, 17.99)

    assert sent[0]["kwargs"]["message"]["data"] == {
        "current_price": 17.99,
        "previous_price": 19.99,
        "change_percent": -10.01,
        "recommendation_id": None,
    }


async def test_a_product_that_had_no_price_has_no_change_percent(sent):
    await emit_price_changed(uuid4(), uuid4(), Decimal("0"), Decimal("12.50"))
    await emit_price_changed(uuid4(), uuid4(), None, Decimal("12.50"))

    assert [
        (e["kwargs"]["message"]["data"]["previous_price"], e["kwargs"]["message"]["data"]["change_percent"])
        for e in sent
    ] == [
        (0.0, None),
        (None, None),
    ]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (Decimal("29.49"), Decimal("29.49")),
        (Decimal("29.49"), 29.49),  # the same price, once as a float
        (Decimal("29.490"), Decimal("29.49")),
        (Decimal("29.49"), None),
    ],
)
async def test_nothing_is_sent_when_the_price_did_not_change(sent, old, new):
    await emit_price_changed(uuid4(), uuid4(), old, new)

    assert sent == []


async def test_a_broadcast_helper_that_raises_does_not_raise():
    helper = AsyncMock(side_effect=RuntimeError("boom"))

    with patch.object(importlib.import_module("core.websocket"), "broadcast_price_update", helper):
        await emit_price_changed(uuid4(), uuid4(), Decimal("1.00"), Decimal("2.00"))

    helper.assert_awaited_once()


async def test_a_hung_redis_holds_the_caller_up_for_the_cap_at_most(monkeypatch):
    monkeypatch.setattr(price_events, "_BROADCAST_TIMEOUT_SECONDS", 0.05)

    async def hang(envelope):
        await asyncio.Event().wait()

    with patch.object(importlib.import_module("core.websocket"), "_publish_best_effort", hang):
        started = time.monotonic()
        await emit_price_changed(uuid4(), uuid4(), Decimal("1.00"), Decimal("2.00"))
        elapsed = time.monotonic() - started

    assert elapsed < 1.0


# =====================================================================
# PricePushService.push_price_to_platform
# =====================================================================


@pytest.fixture
def push(mock_core_config, monkeypatch):
    """push_price_to_platform(new_price, product, result) -> (outcome, session, events in order with the commits).

    The store accepts the price (result "success") or refuses it; the session hands out the
    variant link and `product` (None: no product row) and logs its commits, from the moment
    the store was asked: the one before gives the connection back while it answers (BUG-726).

    The service is a copy imported for the test, and the cached one is put back afterwards:
    a test file collected earlier may hold one bound to its stand-ins in sys.modules
    (tests/test_price_push_service.py imports it with SyncService replaced by a lambda).
    """
    name = "services.integration.price_push_service"
    package = importlib.import_module("services.integration")
    monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setattr(package, "price_push_service", getattr(package, "price_push_service", None), raising=False)
    module = importlib.import_module(name)
    schemas = importlib.import_module("services.integration.schemas")
    log = []

    async def call(new_price, product, result="success"):
        session = AsyncMock()
        session.add = MagicMock()
        session.commit = AsyncMock(side_effect=lambda: log.append("commit") if store.update_price.called else None)
        link = MagicMock(external_product_id="ext-1", external_variant_id="var-1")
        session.execute = AsyncMock(
            side_effect=[
                MagicMock(scalars=MagicMock(return_value=MagicMock(first=MagicMock(return_value=link)))),
                MagicMock(scalars=MagicMock(return_value=MagicMock(first=MagicMock(return_value=product)))),
            ]
        )
        store = MagicMock()
        store.update_price = AsyncMock(
            return_value=SimpleNamespace(
                result=schemas.PriceUpdateResult(result), old_price=None, error=None if result == "success" else "no"
            )
        )
        integration = MagicMock(store_url="test-store.myshopify.com", access_token_encrypted="enc")
        service = module.PricePushService(session)
        service._get_integration = AsyncMock(return_value=integration)

        async def publish(envelope):
            log.append(envelope)

        with (
            patch.object(module.SyncService, "get_service", MagicMock(return_value=store)),
            patch.object(module, "decrypt_token", MagicMock(return_value="token")),
            patch.object(importlib.import_module("core.websocket"), "_publish_best_effort", publish),
        ):
            outcome = await service.push_price_to_platform(uuid4(), product.id if product else uuid4(), new_price)
        return outcome, session, log

    return call


async def test_a_pushed_price_sends_one_price_update_after_the_commit(push):
    owner = uuid4()
    product = MagicMock(id=uuid4(), user_id=owner, current_price=Decimal("19.99"))

    outcome, _session, log = await push(17.99, product)

    assert outcome["success"] is True
    assert product.current_price == 17.99
    assert log == [
        "commit",
        price_update(
            product.id,
            owner,
            {"current_price": 17.99, "previous_price": 19.99, "change_percent": -10.01, "recommendation_id": None},
        ),
    ]


async def test_a_pushed_price_that_is_the_products_price_already_sends_nothing(push):
    product = MagicMock(id=uuid4(), user_id=uuid4(), current_price=Decimal("17.99"))

    outcome, _session, log = await push(17.99, product)

    assert outcome["success"] is True
    assert log == ["commit"]


async def test_a_price_the_store_refused_sends_nothing(push):
    product = MagicMock(id=uuid4(), user_id=uuid4(), current_price=Decimal("19.99"))

    outcome, _session, log = await push(17.99, product, result="failed")

    assert outcome["success"] is False
    assert log == []


async def test_a_push_for_a_product_without_a_row_sends_nothing(push):
    outcome, _session, log = await push(17.99, None)

    assert outcome["success"] is True
    assert log == ["commit"]
