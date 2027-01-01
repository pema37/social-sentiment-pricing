"""
Auto-fixing a price mismatch pushes through the link whose price did not match.

_auto_fix_price_mismatches (Celery task auto_fix_mismatches) runs the verification, then
pushes our price for each mismatch. It looked the link up again by product alone and took
the product's first sync-enabled link: for a product linked to two stores, the price went to
whichever store that link belonged to, possibly the one whose price matched, and never to the
one that did not (the regression verifier's finding). Variant links lost their variant: the
push went to the product, not to the variant that mismatched. Now each mismatch carries its
link, and the push goes through that link's integration, product and variant.

BUG-556 (2026-12-24): a product whose stores, or variants, do not share one price is skipped,
as every other push skips it. The product has one price, and the auto-fix wrote it over the
prices of the other variants. Decided from the prices the verification has just read. And the
products of a store whose token cannot be had are named in the result, with the reason.

The real task, the real model classes on SQLite, the real WooCommerce service; the stores
behind an httpx.MockTransport (conftest.py) that remember the prices they are sent.
"""

import asyncio
import base64
import importlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlmodel import delete, select

RECONNECT = "CREDENTIALS_INVALID_RECONNECT_REQUIRED"

STORE_A = "https://store-a.example"
STORE_B = "https://store-b.example"
KEYS = {STORE_A: "ck_aaaaaaaa:cs_aaaaaaaa", STORE_B: "ck_bbbbbbbb:cs_bbbbbbbb"}
SHOP = "my-store.myshopify.com"


class FakeStore:
    """
    A WooCommerce store: GET answers the prices of a product or of a variation, PUT changes them.

    A product's answer has its variations' prices too, as Shopify's has for its variants. With
    ids_only it has their ids alone, as WooCommerce's really has.
    """

    def __init__(self, network, base, products, ids_only=False):
        self.base = base
        self.ids_only = ids_only
        self.products = products  # {product id: {"price": str, "variations": {variation id: str}}}
        for product_id, product in products.items():
            url = f"{base}/wp-json/wc/v3/products/{product_id}"
            network.answer("GET", url, self.get)
            network.answer("PUT", url, self.put)
            for variation_id in product.get("variations", {}):
                network.answer("GET", f"{url}/variations/{variation_id}", self.get_variation)
                network.answer("PUT", f"{url}/variations/{variation_id}", self.put)

    def get_variation(self, request: httpx.Request) -> httpx.Response:
        product_id, _, variation_id = request.url.path.split("/")[-3:]
        price = self.products[product_id]["variations"][variation_id]
        return httpx.Response(200, json={"id": int(variation_id), "price": price})

    def get(self, request: httpx.Request) -> httpx.Response:
        product_id = request.url.path.rstrip("/").split("/")[-1]
        product = self.products[product_id]
        if product["price"] is None:
            return httpx.Response(404, json={"code": "not_found"})
        variations = [
            int(vid) if self.ids_only else {"id": int(vid), "price": price}
            for vid, price in product.get("variations", {}).items()
        ]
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


async def store(db, tables, owner, url, status="active", keys=None):
    encrypt = importlib.import_module("core.encryption").encrypt_token
    integration = tables.Integration(
        user_id=owner,
        platform=tables.EcommercePlatform.WOOCOMMERCE,
        store_url=url,
        status=tables.IntegrationStatus(status),
        access_token_encrypted=keys or encrypt(KEYS[url]),
    )
    db.add(integration)
    await db.commit()
    return integration.id


async def link(db, tables, product_id, integration_id, external_id, variant=None, stored_price=None):
    row = tables.ProductIntegrationLink(
        product_id=product_id,
        integration_id=integration_id,
        external_product_id=external_id,
        external_variant_id=variant,
        external_price=stored_price,
    )
    db.add(row)
    await db.commit()
    return row.id


async def links(db, tables):
    db.expire_all()
    return {row.id: row for row in (await db.execute(select(tables.ProductIntegrationLink))).scalars().all()}


def counts(results) -> dict:
    return {key: results[key] for key in ("found", "fixed", "failed", "skipped")}


async def test_a_product_linked_to_two_stores_is_fixed_in_each_with_that_stores_keys(task, network, db, tables):
    """Both stores have one other price. The first push does not keep the second from being made."""
    network.resolve("store-a.example")
    network.resolve("store-b.example")
    store_a = FakeStore(network, STORE_A, {"101": {"price": "25.00"}})
    store_b = FakeStore(network, STORE_B, {"202": {"price": "25.00"}})
    owner = uuid4()
    product = tables.Product(user_id=owner, name="Linked twice", current_price=Decimal("19.99"))
    db.add(product)
    await db.commit()
    link_ids = [
        await link(db, tables, product.id, await store(db, tables, owner, url), external_id, stored_price=25.0)
        for url, external_id in ((STORE_A, "101"), (STORE_B, "202"))
    ]

    results = await task._auto_fix_price_mismatches(dry_run=False)

    assert counts(results) == {"found": 2, "fixed": 2, "failed": 0, "skipped": 0}
    assert sorted(pushes(network)) == [
        (f"{STORE_A}/wp-json/wc/v3/products/101", basic(KEYS[STORE_A])),
        (f"{STORE_B}/wp-json/wc/v3/products/202", basic(KEYS[STORE_B])),
    ]
    assert (store_a.products["101"]["price"], store_b.products["202"]["price"]) == ("19.99", "19.99")
    after = await links(db, tables)
    assert all(after[link_id].last_price_push_at is not None for link_id in link_ids)


async def test_variants_at_one_other_price_are_fixed_as_those_variants(task, network, db, tables):
    """Two variant links of one product in one store: each push goes to its variation, not to the product."""
    network.resolve("store-a.example")
    store_a = FakeStore(network, STORE_A, {"101": {"price": "12.00", "variations": {"11": "12.00", "12": "12.00"}}})
    owner = uuid4()
    product = tables.Product(user_id=owner, name="Two variants", current_price=Decimal("10.00"))
    db.add(product)
    await db.commit()
    integration = await store(db, tables, owner, STORE_A)
    for variant in ("11", "12"):
        await link(db, tables, product.id, integration, "101", variant=variant)

    results = await task._auto_fix_price_mismatches(dry_run=False)

    assert counts(results) == {"found": 2, "fixed": 2, "failed": 0, "skipped": 0}
    assert sorted(url for url, _ in pushes(network)) == [
        f"{STORE_A}/wp-json/wc/v3/products/101/variations/11",
        f"{STORE_A}/wp-json/wc/v3/products/101/variations/12",
    ]
    assert store_a.products["101"] == {"price": "12.00", "variations": {"11": "10.00", "12": "10.00"}}


@pytest.mark.parametrize(
    "variants, found",
    [
        pytest.param({"11": "10.00", "12": "12.00"}, 1, id="one has our price"),
        pytest.param({"11": "12.00", "12": "12.50"}, 2, id="none has our price"),
    ],
)
async def test_variants_at_different_prices_keep_them(task, network, db, tables, variants, found):
    """BUG-556. The prices last synced are the same: the merchant changed one in the store since."""
    network.resolve("store-a.example")
    store_a = FakeStore(network, STORE_A, {"101": {"price": "10.00", "variations": dict(variants)}})
    owner = uuid4()
    product = tables.Product(user_id=owner, name="Two variants", current_price=Decimal("10.00"))
    db.add(product)
    await db.commit()
    integration = await store(db, tables, owner, STORE_A)
    for variant in variants:
        await link(db, tables, product.id, integration, "101", variant=variant, stored_price=12.0)

    results = await task._auto_fix_price_mismatches(dry_run=False)

    assert counts(results) == {"found": found, "fixed": 0, "failed": 0, "skipped": found}
    assert {detail["error_code"] for detail in results["details"]} == {"VARIANT_PRICES_DIFFER"}
    assert pushes(network) == []
    assert store_a.products["101"]["variations"] == variants


@pytest.mark.parametrize("ours", ["10.00", "12.00"], ids=["the product has another price", "the product has our price"])
async def test_variations_named_by_id_only_keep_their_prices(task, network, db, tables, ours):
    """BUG-830. The product's price is its lowest variation's: each link was taken to have it, and got ours."""
    network.resolve("store-a.example")
    variations = {"11": "12.00", "12": "20.00"}
    store_a = FakeStore(network, STORE_A, {"101": {"price": "12.00", "variations": dict(variations)}}, ids_only=True)
    owner = uuid4()
    product = tables.Product(user_id=owner, name="Two variants", current_price=Decimal(ours))
    db.add(product)
    await db.commit()
    integration = await store(db, tables, owner, STORE_A)
    for variant, price in variations.items():
        await link(db, tables, product.id, integration, "101", variant=variant, stored_price=float(price))

    results = await task._auto_fix_price_mismatches(dry_run=False)

    assert counts(results) == {"found": 0, "fixed": 0, "failed": 0, "skipped": 0}
    assert pushes(network) == []
    assert store_a.products["101"]["variations"] == variations
    stored = [row.external_price for row in (await links(db, tables)).values()]
    assert sorted(stored) == [12.0, 20.0]  # which tells every other push that the two differ


@pytest.mark.parametrize("other", ["has our price", "cannot be read", "is in error"])
async def test_a_store_keeps_its_price_when_another_has_or_may_have_a_different_one(task, network, db, tables, other):
    """A product linked to two stores. A price that is not known stops the fix too, as it stops a push."""
    network.resolve("store-a.example")
    network.resolve("store-b.example")
    FakeStore(network, STORE_A, {"101": {"price": "25.00"}})
    if other != "is in error":  # that store is not asked
        FakeStore(network, STORE_B, {"202": {"price": "19.99" if other == "has our price" else None}})
    owner = uuid4()
    product = tables.Product(user_id=owner, name="Linked twice", current_price=Decimal("19.99"))
    db.add(product)
    await db.commit()
    await link(db, tables, product.id, await store(db, tables, owner, STORE_A), "101", stored_price=25.0)
    second = await store(db, tables, owner, STORE_B, status="error" if other == "is in error" else "active")
    await link(db, tables, product.id, second, "202", stored_price=25.0)

    results = await task._auto_fix_price_mismatches(dry_run=False)

    assert counts(results) == {"found": 1, "fixed": 0, "failed": 0, "skipped": 1}
    [detail] = results["details"]
    assert detail["error_code"] == ("VARIANT_PRICES_DIFFER" if other == "has our price" else "VARIANT_PRICE_UNKNOWN")
    assert pushes(network) == []
    if other == "is in error":
        assert {str(request.url.host) for request in network.requests} == {"store-a.example"}


async def two_mismatches(db, tables, owner, integration):
    """What the verification reports of two products linked to this store."""
    mismatches = []
    for number in ("101", "102"):
        product = tables.Product(user_id=owner, name=number, current_price=Decimal("10.00"))
        db.add(product)
        await db.commit()
        link_id = await link(db, tables, product.id, integration, number)
        mismatches.append({"product_id": str(product.id), "link_id": str(link_id), "variants_differ": False})
    return mismatches


async def test_keys_that_cannot_be_read_ask_for_a_reconnect(task, network, db, tables, monkeypatch):
    """BUG-012. Two mismatches of one store, whose keys changed after the verification read its prices."""
    owner = uuid4()
    integration = await store(db, tables, owner, STORE_A, keys=b"encrypted-under-another-key")
    mismatches = await two_mismatches(db, tables, owner, integration)
    monkeypatch.setattr(task, "_verify_all_price_syncs", AsyncMock(return_value={"mismatches": mismatches}))

    results = await task._auto_fix_price_mismatches(dry_run=False)

    assert counts(results) == {"found": 2, "fixed": 0, "failed": 2, "skipped": 0}
    assert results["details"] == [{**mismatch, "error_code": "CREDENTIALS_INVALID"} for mismatch in mismatches]
    assert network.requests == []
    row = await db.get(tables.Integration, integration, populate_existing=True)
    assert (row.status, row.error_message) == (tables.IntegrationStatus.ERROR, RECONNECT)


@pytest.mark.parametrize(
    ("answer", "sent", "error_code", "status"),
    [
        pytest.param(httpx.Response(503), 2, "TOKEN_REFRESH_UNAVAILABLE", "active", id="Shopify is busy"),
        pytest.param(
            httpx.Response(401, json={"error": "invalid_grant"}), 1, "CREDENTIALS_INVALID", "error", id="a dead token"
        ),
    ],
)
async def test_an_expired_token_is_refreshed_once_for_all_products_of_a_shop(
    task, network, db, tables, monkeypatch, answer, sent, error_code, status
):
    """BUG-556: a dead refresh token went to Shopify again for every product, and the result named none of them."""
    network.answer("POST", f"https://{SHOP}/admin/oauth/access_token", answer)
    encrypt = importlib.import_module("core.encryption").encrypt_token
    shop = tables.Integration(
        user_id=uuid4(),
        platform=tables.EcommercePlatform.SHOPIFY,
        store_url=SHOP,
        status=tables.IntegrationStatus.ACTIVE,
        access_token_encrypted=encrypt("shpat_expired"),
        refresh_token_encrypted=encrypt("shprt_the_refresh_token"),
        token_expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    db.add(shop)
    await db.commit()
    mismatches = await two_mismatches(db, tables, shop.user_id, shop.id)
    monkeypatch.setattr(task, "_verify_all_price_syncs", AsyncMock(return_value={"mismatches": mismatches}))

    results = await task._auto_fix_price_mismatches(dry_run=False)

    assert counts(results) == {"found": 2, "fixed": 0, "failed": 2, "skipped": 0}
    assert results["details"] == [{**mismatch, "error_code": error_code} for mismatch in mismatches]
    assert len(network.requests) == sent  # one refresh, tried again when Shopify is busy
    row = await db.get(tables.Integration, shop.id, populate_existing=True)
    assert row.status == tables.IntegrationStatus(status)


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
    assert mismatch["variants_differ"] is False
    assert pushes(network) == []


async def test_each_fix_is_stored_before_the_next_push(task, db, tables, monkeypatch):
    """
    2026-12-24 (BUG-828): the links' new prices were stored once, at the end. Celery's time limit
    could cut that off, and a product unlinked meanwhile made it fail for all.
    """
    owner = uuid4()
    integration = await store(db, tables, owner, STORE_B)
    mismatches = []
    for external_id in ("201", "202", "203", "204"):
        product = tables.Product(user_id=owner, name=f"Product {external_id}", current_price=Decimal("19.99"))
        db.add(product)
        await db.commit()
        mismatches.append(
            {
                "product_id": str(product.id),
                "product_name": product.name,
                "platform_price": 25.0,
                "link_id": str(await link(db, tables, product.id, integration, external_id)),
            }
        )

    async def verification():
        return {"mismatches": mismatches}

    async def update_price(self, *, store_url, access_token, request):
        if request.external_product_id == "202":
            row = tables.ProductIntegrationLink
            await db.execute(delete(row).where(row.external_product_id == "202"))
            await db.commit()
        if request.external_product_id == "204":
            raise asyncio.CancelledError  # what run_async makes of the limit
        return SimpleNamespace(result=SimpleNamespace(value="success"))

    monkeypatch.setattr(task, "_verify_all_price_syncs", verification)
    monkeypatch.setattr(task.WooCommerceService, "update_price", update_price)

    with pytest.raises(asyncio.CancelledError):
        await task._auto_fix_price_mismatches(dry_run=False)

    after = await links(db, tables)
    assert {row.external_product_id: row.external_price for row in after.values()} == {
        "201": 19.99,
        "203": 19.99,
        "204": None,
    }
