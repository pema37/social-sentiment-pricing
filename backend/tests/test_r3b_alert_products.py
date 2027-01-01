"""
An alert for chosen products (2026-12-23): POST and PATCH /alerts/configurations store the
products' ids as text.

alert_configurations.product_ids is an array of strings. The routes passed the request's UUIDs
on, and asyncpg refuses a UUID for a text ("expected str, got UUID"): saving an alert for chosen
products always answered 503 "A database error occurred. Please try again later.". The sessions
of the existing tests are stand-ins or SQLite, which take either.

The routes run here on a stand-in session that checks what asyncpg checks. The module is loaded
by its file name, on the real core.config, as in tests/test_r3b_rule_deletion.py.
"""

import contextlib
import importlib
import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from models.alert import AlertConfiguration, AlertType

# The first test pays for importing the models and the route module.
pytestmark = pytest.mark.timeout(180)

ROUTE_FILE = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "alerts" / "configurations.py"
MODULE_NAME = "r3b_alert_products_tests_configurations"

USER = SimpleNamespace(id=uuid4())
PRODUCTS = [uuid4(), uuid4()]


class _Session:
    """Holds one row; commit() refuses what asyncpg refuses for the array of strings."""

    def __init__(self, row=None):
        self.row = row

    async def execute(self, _statement):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: self.row))

    def add(self, row):
        self.row = row

    async def commit(self):
        for value in self.row.product_ids or []:
            if not isinstance(value, str):
                raise TypeError(f"invalid input for query argument: expected str, got {type(value).__name__}")

    async def refresh(self, _row):
        pass


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: everything is loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: everything is loaded on the real core.logging."""


_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module")
def routes():
    """configurations.py on freshly imported application modules."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    spec = importlib.util.spec_from_file_location(MODULE_NAME, ROUTE_FILE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost: not here.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            spec.loader.exec_module(module)
        yield module
    finally:
        del sys.modules[MODULE_NAME]
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


def _undecorated(route):
    """The route without the rate limiter (which needs a real request)."""
    return getattr(route, "__wrapped__", route)


async def _create(routes, **fields):
    session = _Session()
    config = routes.AlertConfigurationCreate(name="Reviews", alert_type=AlertType.SENTIMENT_DROP, **fields)
    await _undecorated(routes.create_alert_configuration)(None, config, session, USER)
    return session.row


async def _update(routes, stored, **fields):
    row = AlertConfiguration(user_id=USER.id, name="Reviews", alert_type=AlertType.SENTIMENT_DROP, product_ids=stored)
    session = _Session(row)
    updates = routes.AlertConfigurationUpdate(**fields)
    await _undecorated(routes.update_alert_configuration)(None, row.id, updates, session, USER)
    return session.row


async def test_a_new_alert_stores_the_chosen_products_as_text(routes):
    row = await _create(routes, product_ids=PRODUCTS)

    assert row.product_ids == [str(product_id) for product_id in PRODUCTS]


async def test_a_new_alert_for_every_product_has_no_list(routes):
    assert (await _create(routes, product_ids=None)).product_ids is None
    assert (await _create(routes)).product_ids is None


@pytest.mark.parametrize("request_model", ["AlertConfigurationCreate", "AlertConfigurationUpdate"])
def test_an_empty_list_is_refused(routes, request_model):
    """It stands for the deleted products of an alert (services/notification/alert_scope.py)."""
    with pytest.raises(ValidationError) as refused:
        getattr(routes, request_model)(name="Reviews", alert_type=AlertType.SENTIMENT_DROP, product_ids=[])

    assert [error["loc"] for error in refused.value.errors()] == [("product_ids",)]


async def test_a_changed_alert_stores_the_chosen_products_as_text(routes):
    row = await _update(routes, None, product_ids=PRODUCTS)

    assert row.product_ids == [str(product_id) for product_id in PRODUCTS]


async def test_an_alert_goes_back_to_every_product(routes):
    assert (await _update(routes, [str(PRODUCTS[0])], product_ids=None)).product_ids is None


async def test_a_change_of_something_else_keeps_the_products(routes):
    row = await _update(routes, [str(PRODUCTS[0])], name="Reviews of the serum")

    assert (row.name, row.product_ids) == ("Reviews of the serum", [str(PRODUCTS[0])])


async def test_the_answer_gives_the_ids_back(routes):
    row = await _create(routes, product_ids=PRODUCTS)
    row.created_at = row.updated_at = datetime.now(UTC)

    assert routes.AlertConfigurationRead.model_validate(row).product_ids == PRODUCTS


LAST_ALERT = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
CHOSEN = {"product_ids": [str(PRODUCTS[0])], "conditions": {"threshold_percent": 10}}


@pytest.mark.parametrize(
    ("before", "change", "last_alert"),
    [
        ({"is_active": False}, {"is_active": True}, None),
        ({"channels": []}, {"channels": ["in_app"]}, None),
        ({"is_active": False, "channels": []}, {"is_active": True}, LAST_ALERT),  # still off: no channel
        ({"is_active": False}, {"name": "Reviews of the serum"}, LAST_ALERT),
        ({}, {"is_active": False}, LAST_ALERT),
        ({}, {"is_active": True, "channels": ["in_app", "email"]}, LAST_ALERT),
        (CHOSEN, {"product_ids": PRODUCTS}, None),
        (CHOSEN, {"product_ids": None}, None),
        (CHOSEN, {"product_ids": PRODUCTS[:1], "conditions": {"threshold_percent": 10}}, LAST_ALERT),  # as they were
        (CHOSEN, {"conditions": {"threshold_percent": 5}}, None),
        (CHOSEN, {"cooldown_minutes": 5, "max_per_day": 50}, LAST_ALERT),
    ],
)
async def test_an_alert_that_is_switched_on_or_watches_something_else_starts_again(routes, before, change, last_alert):
    """
    Its next alert reports what came since its last one: for an alert that was off since December 1 that
    would be all that happened while it was off, and for a lower threshold all that did not reach the old one.
    """
    row = AlertConfiguration(
        user_id=USER.id,
        alert_type=AlertType.PRICE_APPLIED,
        last_triggered_at=LAST_ALERT,
        **{"name": "Reviews", "is_active": True, "channels": ["in_app"], **before},
    )
    updates = routes.AlertConfigurationUpdate(**change)

    await _undecorated(routes.update_alert_configuration)(None, row.id, updates, _Session(row), USER)

    assert row.last_triggered_at == last_alert
