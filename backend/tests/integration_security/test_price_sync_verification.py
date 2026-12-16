"""
The price-sync verification task (Celery beat, every 6 hours) counts what it finds.

_verify_all_price_syncs wrote link.last_sync_verified_at for every price that matched.
ProductIntegrationLink has no such field (no migration creates the column), so SQLModel
raised ValueError there: each matching price was counted as matched AND as an error
carrying that exception's text. The task now records the read in the fields the sync code
keeps for it (external_price, last_price_pull_at).

The real task, the real model classes on SQLite, the real WooCommerce service; the store
behind an httpx.MockTransport (conftest.py).
"""

import importlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest_asyncio
from sqlmodel import select

STORE = "https://shop.example"
KEYS = "ck_0123456789:cs_0123456789"


def store_product(product_id: int, price: str) -> httpx.Response:
    return httpx.Response(200, json={"id": product_id, "name": f"Product {product_id}", "price": price})


@pytest_asyncio.fixture
async def catalogue(network, session_factory, db, tables, monkeypatch):
    """
    One WooCommerce store and three linked products: the store's price matches ours (20.02
    against 19.99, within the 0.05 the task allows), the store's price differs, and the
    store cannot give a price (404).
    """
    tasks = importlib.import_module("workers.tasks.sync_verification_tasks")
    monkeypatch.setattr(tasks, "get_task_session_maker", lambda: session_factory)
    encrypt = importlib.import_module("core.encryption").encrypt_token
    network.resolve("shop.example")
    network.answer("GET", f"{STORE}/wp-json/wc/v3/products/101", store_product(101, "20.02"))
    network.answer("GET", f"{STORE}/wp-json/wc/v3/products/102", store_product(102, "12.00"))
    network.answer("GET", f"{STORE}/wp-json/wc/v3/products/103", httpx.Response(404, json={"code": "not_found"}))

    owner = uuid4()
    integration = tables.Integration(
        user_id=owner,
        platform=tables.EcommercePlatform.WOOCOMMERCE,
        store_url=STORE,
        status=tables.IntegrationStatus.ACTIVE,
        access_token_encrypted=encrypt(KEYS),
    )
    products = {
        name: tables.Product(user_id=owner, name=name, current_price=Decimal(price))
        for name, price in (("matching", "19.99"), ("mismatching", "10.00"), ("unreadable", "5.00"))
    }
    db.add_all([integration, *products.values()])
    await db.commit()
    links = {
        name: tables.ProductIntegrationLink(
            product_id=products[name].id, integration_id=integration.id, external_product_id=external_id
        )
        for name, external_id in (("matching", "101"), ("mismatching", "102"), ("unreadable", "103"))
    }
    db.add_all(links.values())
    await db.commit()
    return (
        tasks,
        {name: product.id for name, product in products.items()},
        {name: link.id for name, link in links.items()},
    )


async def test_a_matching_a_mismatching_and_an_unreadable_price(catalogue, db, tables):
    tasks, product_ids, link_ids = catalogue
    started = datetime.now(UTC)

    results = await tasks._verify_all_price_syncs()

    assert {key: results[key] for key in ("checked", "matched", "mismatched", "errors")} == {
        "checked": 3,
        "matched": 1,
        "mismatched": 1,
        "errors": 1,
    }
    assert results["error_details"] == [
        {
            "product_id": str(product_ids["unreadable"]),
            "product_name": "unreadable",
            "error": "Could not fetch price from platform",
        }
    ]
    [mismatch] = results["mismatches"]
    assert (mismatch["product_id"], mismatch["our_price"], mismatch["platform_price"]) == (
        str(product_ids["mismatching"]),
        10.0,
        12.0,
    )

    db.expire_all()
    links = {row.id: row for row in (await db.execute(select(tables.ProductIntegrationLink))).scalars().all()}
    matching = links[link_ids["matching"]]
    assert matching.external_price == 20.02  # the store's price, not ours
    assert started - timedelta(seconds=1) <= matching.last_price_pull_at <= datetime.now(UTC) + timedelta(seconds=1)
    for name in ("mismatching", "unreadable"):
        assert (links[link_ids[name]].external_price, links[link_ids[name]].last_price_pull_at) == (None, None)
