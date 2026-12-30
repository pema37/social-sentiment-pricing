"""The dashboard counts the same unread alerts as the bell (BUG-916, 2026-12-24).

An alert stays PENDING until the merchant acknowledges it, and the bell and the alerts page count
those. The dashboard and the analytics page counted SENT ones, a status no code sets: always 0.
"""

import importlib
import importlib.util
import sys
from pathlib import Path

import pytest_asyncio
from sqlmodel import SQLModel

from .conftest import SQLITE_TYPES

ALERT_ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "alerts" / "management.py"


@pytest_asyncio.fixture
async def everything(sqlite):
    """Every table of the application, not only those conftest.py makes: the dashboard reads many."""
    importlib.import_module("models")
    sqlite.engine.dialect.colspecs = {**sqlite.engine.dialect.colspecs, **SQLITE_TYPES}
    async with sqlite.engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)


async def test_the_dashboard_and_the_bell_say_the_same(everything, db, tables, monkeypatch):
    alerts = importlib.import_module("models.alert")
    service = importlib.import_module("services.analytics.analytics_service")
    # From its file: importing api.v1.routes.alerts would run api/v1/routes/__init__.py, with every router
    spec = importlib.util.spec_from_file_location("integration_security_alert_routes", ALERT_ROUTES)
    routes = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, routes)
    spec.loader.exec_module(routes)
    merchants = [tables.User(email=f"{name}@example.com", hashed_password="x", is_active=True) for name in ("a", "b")]
    db.add_all(merchants)
    await db.flush()
    for merchant, status in (
        (merchants[0], alerts.AlertStatus.PENDING),
        (merchants[0], alerts.AlertStatus.PENDING),
        (merchants[0], alerts.AlertStatus.ACKNOWLEDGED),
        (merchants[1], alerts.AlertStatus.PENDING),
    ):
        alert_type = alerts.AlertType.COMPETITOR_PRICE_CHANGE
        db.add(alerts.Alert(user_id=merchant.id, alert_type=alert_type, title="t", message="m", status=status))
    await db.commit()

    dashboard = await service.AnalyticsService(db, merchants[0].id).get_dashboard_overview()
    bell = await routes.get_unread_count(request=None, session=db, current_user=merchants[0])

    assert (dashboard.unread_alerts, bell) == (2, {"unread_count": 2})


async def test_the_analytics_page_gets_a_count_for_each_status(everything, db, tables):
    """BUG-1123: the answer had none, so the "By Status" chart was empty for every merchant."""
    alerts = importlib.import_module("models.alert")
    service = importlib.import_module("services.analytics.analytics_service")
    merchant = tables.User(email="a@example.com", hashed_password="x", is_active=True)
    db.add(merchant)
    await db.flush()
    for status in ("pending", "pending", "acknowledged", "resolved"):
        alert_type, stored = alerts.AlertType.COMPETITOR_PRICE_CHANGE, alerts.AlertStatus(status)
        db.add(alerts.Alert(user_id=merchant.id, alert_type=alert_type, title="t", message="m", status=stored))
    await db.commit()

    answer = await service.AnalyticsService(db, merchant.id).get_alert_analytics()

    assert answer.model_dump()["by_status"] == {"pending": 2, "acknowledged": 1, "resolved": 1}
