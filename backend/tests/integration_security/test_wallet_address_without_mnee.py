"""
PUT /payments/wallet without the MNEE settings (BUG-1064).

The route asked for the MNEE service to check the address's format, and ignored its answer. Without
MNEE_API_KEY it answered 500, while the address could be read and removed. An address with a character
that no BSV address has (0, O, I, l) was stored.

The real route, loaded from its file, a real AsyncSession on SQLite. Nothing leaves the process.
"""

import importlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlmodel import select

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

ROUTE = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "payments" / "wallet.py"
WALLET = "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"


@pytest_asyncio.fixture
async def shop(real_application_modules, sqlite, session_factory, db, tables, settings, monkeypatch):
    """The wallet routes for a signed-in merchant, without the MNEE settings."""
    spec = importlib.util.spec_from_file_location("wallet_routes_without_mnee", ROUTE)
    routes = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(routes)
    monkeypatch.setattr(settings, "MNEE_API_KEY", None)
    monkeypatch.setattr(importlib.import_module("services.payment.mnee_service"), "_service_instance", None)

    merchant = tables.User(email="merchant@example.com", hashed_password="not-used-here", is_active=True)
    db.add(merchant)
    await db.commit()

    async def _get_session():
        async with session_factory() as session:
            yield session

    async def _get_current_user(session=Depends(routes.get_session)):  # the route's own session, as in the app
        return await session.get(tables.User, merchant_id)

    merchant_id = merchant.id
    app = FastAPI()
    app.include_router(routes.router, prefix="/api/v1/payments")
    app.dependency_overrides[routes.get_session] = _get_session
    app.dependency_overrides[routes.get_current_user] = _get_current_user

    async def stored():
        db.expire_all()
        return (await db.execute(select(tables.User.bsv_wallet_address))).scalar_one()

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url="https://api.actualprice.test") as client:
        yield SimpleNamespace(client=client, routes=routes, stored=stored)


async def test_an_address_is_stored_without_the_settings(shop):
    answer = await shop.client.put("/api/v1/payments/wallet", json={"bsv_wallet_address": WALLET})

    assert (answer.status_code, answer.json()) == (
        200,
        {"bsv_wallet_address": WALLET, "balance": None, "balance_raw": None},
    )
    assert await shop.stored() == WALLET


async def test_with_the_settings_the_balance_comes_with_it(shop, monkeypatch):
    mnee = SimpleNamespace(get_balance=AsyncMock(return_value={"balance": "34.22", "balance_raw": 3422000}))
    monkeypatch.setattr(shop.routes, "get_mnee_service", lambda: mnee)

    answer = await shop.client.put("/api/v1/payments/wallet", json={"bsv_wallet_address": WALLET})

    assert (answer.status_code, answer.json()) == (
        200,
        {"bsv_wallet_address": WALLET, "balance": "34.22", "balance_raw": 3422000},
    )
    mnee.get_balance.assert_awaited_once_with(WALLET)


@pytest.mark.parametrize("character", ["0", "O", "I", "l", "?", " "])
async def test_an_address_with_a_character_no_address_has_is_refused(shop, character):
    address = WALLET[:-1] + character

    answer = await shop.client.put("/api/v1/payments/wallet", json={"bsv_wallet_address": address})

    assert answer.status_code == 422
    assert await shop.stored() is None
