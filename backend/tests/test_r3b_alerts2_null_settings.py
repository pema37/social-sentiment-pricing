"""
Editing an alert configuration (alerts2, 2026-12-24): a null no longer breaks the merchant's list.

The edit form sends the whole configuration. With no threshold it sent "conditions": null, with no
Slack or webhook URL "channel_settings": null (formDataToUpdateAlertConfig in
frontend/lib/domain/alerts.ts), and PATCH /alerts/configurations/{id} stored every value it was
sent. AlertConfigurationRead refuses a null for both: the PATCH answered 500 although the change
was saved, and from then on GET /alerts/configurations answered 500 for that merchant. Neither
settings page could switch an alert off any more, while the evaluator kept sending them.

Now a null says that there are none: {} for conditions and channel_settings, [] for channels (only
the API can send that one). Rows stored with null before are read the same way. A null for a
setting that cannot be empty is refused with a 422 (its column refused it: a 503).

The routes answer behind a FastAPI app on a real AsyncSession: SQLite in memory, through aiosqlite,
where the ARRAY columns are JSON. The module is loaded by its file name, on the real core.config,
as in tests/test_r3b_alert_products.py. Nothing leaves the process.
"""

import contextlib
import importlib
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import JSON, null
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.alert import AlertConfiguration, AlertType

# The first test pays for importing the models and the route module.
pytestmark = pytest.mark.timeout(300)

ROUTE_FILE = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "alerts" / "configurations.py"
MODULE_NAME = "r3b_alerts2_null_settings_tests_configurations"

USER = SimpleNamespace(id=uuid4())

# The edit form's payload for a configuration with no threshold and no Slack or webhook URL
# (frontend/lib/domain/__tests__/alerts.test.ts pins what it sends now).
EDIT = {
    "name": "Competitor moves",
    "description": None,
    "is_active": True,
    "product_ids": None,
    "channels": ["email", "in_app"],
    "cooldown_minutes": 60,
    "max_per_day": 10,
}
SENT_BEFORE = {**EDIT, "conditions": None, "channel_settings": None}  # and by a page still open
SENT_NOW = {**EDIT, "conditions": {}, "channel_settings": {}}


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


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    """Text column: a column declared UUID has NUMERIC affinity in SQLite and mangles all-digit ids."""
    return "CHAR(32)"


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    """SQLite has no JSONB; its JSON type stores the same documents."""
    return "JSON"


@pytest_asyncio.fixture
async def sessions(monkeypatch):
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    table = AlertConfiguration.__table__
    for column in (table.c.product_ids, table.c.channels):  # Postgres ARRAY(String): SQLite has none
        monkeypatch.setattr(column, "type", JSON())
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[table])
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def api(routes, sessions):
    """A client of the routes, signed in as USER; a server error is a 500 answer, not an exception."""

    async def request_session():
        async with sessions() as session:
            yield session

    application = FastAPI()
    application.state.limiter = routes.limiter
    application.include_router(routes.router)
    application.dependency_overrides[routes.get_session] = request_session
    application.dependency_overrides[routes.get_current_user] = lambda: USER
    routes.limiter.reset()
    transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.actualprice.test") as client:
        yield client
    routes.limiter.reset()


async def _created(api, **fields) -> str:
    """The id of a configuration made through the API."""
    answer = await api.post(
        "/configurations", json={"name": "Alert", "alert_type": "competitor_price_change", **fields}
    )
    assert answer.status_code == 200, answer.text
    return answer.json()["id"]


async def _stored_before(sessions, **fields) -> UUID:
    """The id of a row written straight to the table, as an earlier version left it."""
    row = AlertConfiguration(user_id=USER.id, name="Alert", alert_type=AlertType.COMPETITOR_PRICE_CHANGE, **fields)
    async with sessions() as session:
        session.add(row)
        await session.commit()
    return row.id


async def _row(sessions, config_id) -> AlertConfiguration:
    async with sessions() as session:
        return await session.get(AlertConfiguration, UUID(str(config_id)))


# ---------------------------------------------------------------------------
# The edit form
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("payload", [pytest.param(SENT_BEFORE, id="nulls"), pytest.param(SENT_NOW, id="empty")])
async def test_an_edit_is_saved_and_the_list_still_loads(api, sessions, payload):
    """The merchant takes the threshold and Slack out of an alert."""
    slack = {"slack_webhook_url": "https://hooks.slack.com/services/T0/B0/x"}
    config_id = await _created(api, conditions={"threshold_percent": 10}, channels=["slack"], channel_settings=slack)

    edited = await api.patch(f"/configurations/{config_id}", json=payload)
    listed = await api.get("/configurations")
    read = await api.get(f"/configurations/{config_id}")

    assert [edited.status_code, listed.status_code, read.status_code] == [200, 200, 200]
    assert edited.json() == read.json() == listed.json()[0]
    assert {name: read.json()[name] for name in SENT_NOW} == SENT_NOW
    row = await _row(sessions, config_id)
    assert (row.conditions, row.channel_settings) == ({}, {})


async def test_a_new_alert_takes_a_null_for_none(api):
    config_id = await _created(api, conditions=None, channel_settings=None)

    read = (await api.get(f"/configurations/{config_id}")).json()

    assert (read["conditions"], read["channel_settings"]) == ({}, {})


async def test_what_is_left_out_of_a_change_stays(api):
    config_id = await _created(api, conditions={"threshold_percent": 10}, channels=["email"])

    edited = await api.patch(f"/configurations/{config_id}", json={"is_active": False})

    assert edited.status_code == 200
    kept = {name: edited.json()[name] for name in ("is_active", "conditions", "channels", "cooldown_minutes")}
    assert kept == {
        "is_active": False,
        "conditions": {"threshold_percent": 10},
        "channels": ["email"],
        "cooldown_minutes": 60,
    }


# ---------------------------------------------------------------------------
# Rows stored with null before
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("nothing", [pytest.param(None, id="JSON null"), pytest.param(null(), id="SQL NULL")])
async def test_a_row_stored_with_null_is_read_again(api, sessions, nothing):
    config_id = await _stored_before(sessions, conditions=nothing, channel_settings=nothing, channels=nothing)

    listed = await api.get("/configurations")
    read = await api.get(f"/configurations/{config_id}")

    assert [listed.status_code, read.status_code] == [200, 200]
    for config in (*listed.json(), read.json()):
        assert (config["conditions"], config["channel_settings"], config["channels"]) == ({}, {}, [])


@pytest.mark.parametrize("change", [{"is_active": False}, {"channels": []}, {"channels": ["email"]}])
async def test_an_alert_stored_with_null_can_be_switched_off(api, sessions, change):
    """What /alerts/settings and the notification settings page send for it."""
    config_id = await _stored_before(sessions, conditions=None, channel_settings=None)

    edited = await api.patch(f"/configurations/{config_id}", json=change)

    assert edited.status_code == 200
    assert change.items() <= edited.json().items()


# ---------------------------------------------------------------------------
# The other nulls the API can send
# ---------------------------------------------------------------------------


async def test_a_null_for_the_channels_is_no_channel(api, sessions):
    config_id = await _created(api, channels=["email"])

    edited = await api.patch(f"/configurations/{config_id}", json={"channels": None})
    listed = await api.get("/configurations")

    assert [edited.status_code, listed.status_code] == [200, 200]
    assert edited.json()["channels"] == []
    assert (await _row(sessions, config_id)).channels == []


@pytest.mark.parametrize("setting", ["name", "is_active", "cooldown_minutes", "max_per_day"])
async def test_a_null_for_a_setting_that_cannot_be_empty_is_refused(api, sessions, setting):
    config_id = await _created(api)

    answer = await api.patch(f"/configurations/{config_id}", json={setting: None, "description": "Changed"})

    assert answer.status_code == 422
    assert [error["loc"] for error in answer.json()["detail"]] == [["body", setting]]
    assert (await _row(sessions, config_id)).description is None


@pytest.mark.parametrize("number", ["1e999", "-1e999", "NaN", "Infinity"])
async def test_a_threshold_that_is_no_finite_number_is_not_stored(api, sessions, number):
    """The schema refuses it. FastAPI's own 422 repeats the input, and JSON has no such number: the
    answer was a 500 (BUG-362)."""
    config_id = await _created(api, conditions={"threshold_percent": 10})

    answer = await api.patch(
        f"/configurations/{config_id}",
        content=f'{{"conditions": {{"threshold_percent": {number}}}}}',
        headers={"content-type": "application/json"},
    )

    assert answer.status_code == 422
    assert [error["loc"] for error in answer.json()["detail"]] == [["body", "conditions"]]
    assert (await _row(sessions, config_id)).conditions == {"threshold_percent": 10}


@pytest.mark.parametrize("address", ["owner@example.com", "\\ud800"], ids=["an address", "half a character"])
async def test_a_refusal_does_not_repeat_what_was_sent(api, address):
    """The channel settings can hold a webhook's secret. A lone surrogate, too, made the answer a 500."""
    config_id = await _created(api)

    answer = await api.patch(
        f"/configurations/{config_id}",
        content=f'{{"channel_settings": {{"email": "{address}", "webhook_secret": "made-up-secret"}}}}',
        headers={"content-type": "application/json"},
    )

    assert answer.status_code == 422
    assert [error["loc"] for error in answer.json()["detail"]] == [["body", "channel_settings"]]
    assert "made-up-secret" not in answer.text and "example.com" not in answer.text
