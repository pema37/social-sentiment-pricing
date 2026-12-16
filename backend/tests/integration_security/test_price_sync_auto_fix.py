"""
Auto-fixing a price mismatch pushes through the link whose price did not match.

_auto_fix_price_mismatches (Celery task auto_fix_mismatches) runs the verification, then
pushes our price for each mismatch. It looked the link up again by product alone and took
the product's first sync-enabled link: for a product linked to two stores, the price went to
whichever store that link belonged to, possibly the one whose price matched, and never to the
one that did not (the regression verifier's finding). Variant links lost their variant: the
push went to the product, not to the variant that mismatched. Now each mismatch carries its
link, and the push goes through that link's integration, product and variant.

The real task, the real model classes on SQLite, the real WooCommerce service; the stores
behind an httpx.MockTransport (conftest.py) that remember the prices they are sent.
"""

import base64
import importlib
import json
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

STORE_A = "https://store-a.example"
STORE_B = "https://store-b.example"
KEYS = {STORE_A: "ck_aaaaaaaa:cs_aaaaaaaa", STORE_B: "ck_bbbbbbbb:cs_bbbbbbbb"}


class FakeStore:
    """A WooCommerce store: GET /products/{id} answers its prices, PUT (product or variation) changes them."""

    def __init__(self, network, base, products):
        self.base = base
        self.products = products  # {product id: {"price": str, "variations": {variation id: str}}}
        for product_id, product in products.items():
            url = f"{base}/wp-json/wc/v3/products/{product_id}"
            network.answer("GET", url, self.get)
            network.answer("PUT", url, self.put)
            for variation_id in product.get("variations", {}):
                network.answer("PUT", f"{url}/variations/{variation_id}", self.put)

    def get(self, request: httpx.Request) -> httpx.Response:
        product_id = request.url.path.rstrip("/").split("/")[-1]
        product = self.products[product_id]
        variations = [{"id": int(vid), "price": price} for vid, price in product.get("variations", {}).items()]
        return httpx.Response(
            200, json={"id": int(product_id), "name": "P", "price": product["price"], "variations": variations}
        )

    def put(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.rstrip("/").split("/")
        new_price = json.loads(request.content)["regular_price"]
        if "variations" in parts:
            product_id, variation_id = parts[-3], parts[-1]
            self.products[product_id]["variations"][variation_id] = new_price
        else:
            self.products[parts[-1]]["price"] = new_price
        return httpx.Response(200, json={"id": 1})


def basic(keys: str) -> str:
    return "Basic " + base64.b64encode(keys.encode()).decode()


def pushes(network) -> list[tuple[str, str]]:
    return [
        (str(request.url), request.headers["authorization"]) for request in network.requests if request.method == "PUT"
    ]


@pytest_asyncio.fixture
async def task(session_factory, monkeypatch):
    tasks = importlib.import_module("workers.tasks.sync_verification_tasks")
    monkeypatch.setattr(tasks, "get_task_session_maker", lambda: session_factory)
    return tasks


async def store(db, tables, owner, url):
    encrypt = importlib.import_module("core.encryption").encrypt_token
    integration = tables.Integration(
        user_id=owner,
        platform=tables.EcommercePlatform.WOOCOMMERCE,
        store_url=url,
        status=tables.IntegrationStatus.ACTIVE,
        access_token_encrypted=encrypt(KEYS[url]),
    )
    db.add(integration)
    await db.commit()
    return integration.id


async def link(db, tables, product_id, integration_id, external_id, variant=None):
    row = tables.ProductIntegrationLink(
        product_id=product_id,
        integration_id=integration_id,
        external_product_id=external_id,
        external_variant_id=variant,
    )
    db.add(row)
    await db.commit()
    return row.id


async def links(db, tables):
    db.expire_all()
    return {row.id: row for row in (await db.execute(select(tables.ProductIntegrationLink))).scalars().all()}


@pytest.mark.parametrize("linked_first", ["matching-store", "mismatching-store"])
async def test_a_product_linked_to_two_stores_is_fixed_in_the_store_that_differs(
    task, network, db, tables, linked_first
):
    """Store A has our price, store B another: the push goes to B, with B's keys, and only there."""
    network.resolve("store-a.example")
    network.resolve("store-b.example")
    FakeStore(network, STORE_A, {"101": {"price": "19.99"}})
    store_b = FakeStore(network, STORE_B, {"202": {"price": "25.00"}})
    owner = uuid4()
    product = tables.Product(user_id=owner, name="Linked twice", current_price=Decimal("19.99"))
    db.add(product)
    await db.commit()
    integration_a = await store(db, tables, owner, STORE_A)
    integration_b = await store(db, tables, owner, STORE_B)
    order = [(integration_a, "101"), (integration_b, "202")]
    if linked_first == "mismatching-store":
        order.reverse()
    link_ids = {
        external_id: await link(db, tables, product.id, integration, external_id) for integration, external_id in order
    }

    results = await task._auto_fix_price_mismatches(dry_run=False)

    assert {key: results[key] for key in ("found", "fixed", "failed")} == {"found": 1, "fixed": 1, "failed": 0}
    assert pushes(network) == [(f"{STORE_B}/wp-json/wc/v3/products/202", basic(KEYS[STORE_B]))]
    assert store_b.products["202"]["price"] == "19.99"
    after = await links(db, tables)
    assert after[link_ids["202"]].last_price_push_at is not None
    assert after[link_ids["101"]].last_price_push_at is None


async def test_a_variant_that_differs_is_fixed_as_that_variant(task, network, db, tables):
    """Two variant links of one product in one store: variant 12 differs; the push goes to variation 12."""
    network.resolve("store-a.example")
    store_a = FakeStore(network, STORE_A, {"101": {"price": "10.00", "variations": {"11": "10.00", "12": "12.00"}}})
    owner = uuid4()
    product = tables.Product(user_id=owner, name="Two variants", current_price=Decimal("10.00"))
    db.add(product)
    await db.commit()
    integration = await store(db, tables, owner, STORE_A)
    matching = await link(db, tables, product.id, integration, "101", variant="11")
    differing = await link(db, tables, product.id, integration, "101", variant="12")

    results = await task._auto_fix_price_mismatches(dry_run=False)

    assert {key: results[key] for key in ("found", "fixed", "failed")} == {"found": 1, "fixed": 1, "failed": 0}
    assert pushes(network) == [(f"{STORE_A}/wp-json/wc/v3/products/101/variations/12", basic(KEYS[STORE_A]))]
    assert store_a.products["101"] == {"price": "10.00", "variations": {"11": "10.00", "12": "10.00"}}
    after = await links(db, tables)
    assert after[differing].last_price_push_at is not None
    assert after[matching].last_price_push_at is None


async def test_each_mismatch_names_its_link(task, network, db, tables):
    """What the dry run reports (and the fix uses): the link and the integration of the price that differs."""
    network.resolve("store-b.example")
    FakeStore(network, STORE_B, {"202": {"price": "25.00"}})
    owner = uuid4()
    product = tables.Product(user_id=owner, name="P", current_price=Decimal("19.99"))
    db.add(product)
    await db.commit()
    integration = await store(db, tables, owner, STORE_B)
    link_id = await link(db, tables, product.id, integration, "202")

    results = await task._auto_fix_price_mismatches(dry_run=True)

    [mismatch] = results["details"]
    assert (mismatch["link_id"], mismatch["integration_id"]) == (str(link_id), str(integration))
    assert pushes(network) == []
