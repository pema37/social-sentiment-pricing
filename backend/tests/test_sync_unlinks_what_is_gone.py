"""
What the store no longer has is unlinked, and a store that replaced its products can sync again (2026-12-23).

* BUG-655: a Shopify store with more than one page of products is synced in chunks, and that sync never
  unlinked anything. A product deleted from the store stayed "synced" here, and price changes went to it.
* BUG-574: a full sync unlinks nothing when most of the store's products are missing, as after a failed
  fetch. A store that really replaced most of them could never sync again. The merchant now confirms the
  number (confirm_missing); the store's new items then take the places of the old ones, by their SKU.
* Review of 2026-12-24: when a confirmed sync ended after its unlinking, no later one linked the new items.
* Found on the way: a product linked by its webhook while a sync ran was unlinked by the end of that sync,
  which had read the store before the product existed.
* BUG-666 (2026-12-24): a WooCommerce product that moved to a page the sync had read already, because another
  was deleted meanwhile, was taken for deleted. The store is asked about the missing products first.

The tasks' own code runs from the start of a sync to its end, on the database of
tests/test_r2b_sync_task_outcomes.py (SQLite in memory). The store and celery.chord are stand-ins.
"""

# ruff: noqa: F811

import importlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from celery.exceptions import SoftTimeLimitExceeded

from models.integration import (
    EcommercePlatform,
    Integration,
    IntegrationStatus,
    IntegrationSyncLog,
    ProductIntegrationLink,
)
from models.product import Product
from tests.test_r2b_sync_task_ends import ChunkTask
from tests.test_r2b_sync_task_outcomes import (  # noqa: F401  fixtures and helpers
    RecordedChord,
    database,
    handlers,
    schemas,
    shopify,
    sync_tasks,
    tasks_use,
    unload_modules_imported_by_tests,
    worker_thread,
)
from tests.test_r3b_sync_b_sync_ends import RECONNECT, state_of, write

AN_HOUR_AGO = timedelta(hours=1)
SHOPIFY, WOOCOMMERCE = EcommercePlatform.SHOPIFY, EcommercePlatform.WOOCOMMERCE
FETCH_FAILED = "Could not fetch products from your store. Try again in a few minutes."


def refusal(missing: int, linked: int) -> str:
    return (
        f"{missing} of the {linked} linked store items (each variant of a product is one) were not in what the store returned. "
        "Nothing was unlinked: that many at once is more likely an incomplete fetch than "
        "products deleted from the store. Check the store connection and try again."
    )


class Shop:
    """A store, two products to a page; what is linked to it here; and whole syncs of it."""

    def __init__(self, platform, *, sync_tasks, handlers, schemas, client, database, monkeypatch):
        self.items: dict[str, dict[str | None, str]] = {}  # product id -> {variant id: SKU}
        self.tasks = sync_tasks
        self.database = database
        self.schemas = schemas
        self.monkeypatch = monkeypatch
        self.platform = platform
        self.client = client
        self.handler_services = handlers.ProductSyncHandler._services
        self.store = database.a_store(platform, sync_status="idle")
        self.while_listing = None  # async functions, run once: when the pages have been listed...
        self.while_fetching = None  # ... and before a page is answered
        self.says_they_are_all = True  # the variants it answers with are all the product has
        self.asked: list[list[str]] = []  # the missing products the store was asked about (BUG-666)
        self.chunks: list[dict] = []  # what the last sync sent to its chunks...
        self.body: dict = {}  # ... and to the chord's body
        self._sessions = []
        monkeypatch.setattr(sync_tasks, "CHUNK_SIZE", 2)

    def _session(self):
        self._sessions.append(self.database.sessions())
        return self._sessions[-1]

    # --- the store's side

    async def _list_pages(self, *, store_url, access_token, page_size, product_ids=None, skus=None):
        if product_ids is not None:
            product_ids.update(self.items)
        if skus is not None:
            skus.update(sku for variants in self.items.values() if (sku := next(iter(variants.values()), None)))
        if self.while_listing:
            hook, self.while_listing = self.while_listing, None
            await hook()
        return [None, *(f"after-{end}" for end in range(page_size, len(self.items), page_size))]

    async def _fetch_a_page(self, *, store_url, access_token, cursor, limit):
        if self.while_fetching:
            hook, self.while_fetching = self.while_fetching, None
            await self._sessions[-1].commit()  # one connection: the task's own transaction ends first
            await hook()
        start = int(cursor.removeprefix("after-")) if cursor else 0
        page = list(self.items.items())[start : start + 2]
        end = start + len(page)
        return self.schemas.ProductSyncResult(
            success=True,
            products=[self._product(item, variants) for item, variants in page],
            has_more=end < len(self.items),
            next_cursor=f"after-{end}",
            total=len(self.items) if self.platform == WOOCOMMERCE else None,
        )

    async def _fetch_by_id(self, store_url, access_token, product_ids):
        self.asked.append(product_ids)
        there = [self._product(item, self.items[item]) for item in product_ids if item in self.items]
        return self.schemas.ProductSyncResult(success=True, products=there)

    def _connect(self):
        """The handler's client for the store."""
        self.monkeypatch.setattr(self.client, "fetch_product_cursors", self._list_pages)
        self.monkeypatch.setattr(self.client, "fetch_products", self._fetch_a_page)
        self.monkeypatch.setattr(self.client, "fetch_products_by_id", self._fetch_by_id, raising=False)
        self.monkeypatch.setitem(self.handler_services, self.platform, self.client())

    def _product(self, item, variants):
        made = [
            self.schemas.ExternalProductVariant(id=variant, title=variant, price=12.0, sku=sku)
            for variant, sku in variants.items()
            if variant is not None
        ]
        return self.schemas.ExternalProduct(
            id=item,
            title=f"Item {item}",
            price=12.0,
            sku=next(iter(variants.values()), None),
            variants=made or None,
            variants_complete=self.says_they_are_all,
        )

    # --- what is here

    async def _link(self, sku, item, variants, at):
        async with self.database.sessions() as db:
            product = Product(
                user_id=self.store.user_id,
                name=sku,
                sku=sku,
                base_price=Decimal("10.00"),
                current_price=Decimal("10.00"),
            )
            db.add(product)
            await db.flush()
            db.add_all(
                ProductIntegrationLink(
                    product_id=product.id,
                    integration_id=UUID(self.store.integration),
                    external_product_id=item,
                    external_variant_id=variant,
                    created_at=at,
                    updated_at=at,
                )
                for variant in variants
            )
            await db.commit()

    def linked(self, sku, item, *variants, ago=AN_HOUR_AGO):
        """A product of the merchant, linked to these variants of a store item."""
        self.database.run(self._link(sku, item, variants, datetime.now(UTC) - ago))

    def a_webhook_links(self, sku, item, *variants):
        async def store_it():
            await self._link(sku, item, variants, datetime.now(UTC))

        return store_it

    def links(self, on=True) -> dict:
        """{(product id, variant id): the SKU of the merchant's product} of the store's links that are on (or off)."""
        skus = {product.id: sku for sku, product in self.database.products(self.store.user_id).items()}
        return {
            (link.external_product_id, link.external_variant_id): skus[link.product_id]
            for link in self.database.links(self.store.integration)
            if link.sync_enabled is on
        }

    def skus(self) -> set[str]:
        return set(self.database.products(self.store.user_id))

    @property
    def replacing(self) -> bool:
        """The store's settings say that a replacement is not finished."""
        settings = self.database.get(Integration, self.store.integration).settings
        return bool((settings or {}).get("replacing_products"))

    @property
    def log(self):
        return self.database.get(IntegrationSyncLog, self.store.log)

    @property
    def state(self):
        """(sync_status, error_message) of the integration, which stays ACTIVE."""
        status, message, sync_status = state_of(self.database, self.store)
        assert status == IntegrationStatus.ACTIVE
        return sync_status, message

    # --- a sync, as start_integration_sync starts it

    def sync(self, *, confirm_missing=None, relink=False, then=None, results=lambda results: results) -> dict:
        """
        A whole sync; `relink`: the merchant's "Fix Now". `then` runs once the chunks are queued; `results`
        changes what they report to the chord's body.
        """
        self.monkeypatch.setattr(self.tasks, "get_task_session_maker", lambda: self._session)
        self._connect()
        self.store.log = self.database.a_sync_log(self.store.integration)
        self.database.run(write(self.database, self.store, sync_status="syncing"))
        options = {} if confirm_missing is None else {"confirm_missing": confirm_missing}
        options |= {"adopt_by_sku": True} if relink else {}
        RecordedChord.sent.clear()
        ended = self.database.run(
            self.tasks._orchestrate_sync_inner(
                SimpleNamespace(),
                self.store.integration,
                self.store.user,
                self._session,
                sync_log_id=self.store.log,
                **options,
            )
        )
        if not RecordedChord.sent:
            return ended
        [(header, body)] = RecordedChord.sent
        self.chunks, self.body = [chunk.kwargs for chunk in header.tasks], body.kwargs
        if then:
            then()
        reported = [self.database.run(self.tasks._sync_chunk(ChunkTask(), **chunk)) for chunk in self.chunks]
        # As the result backend gives them back: JSON
        reported = json.loads(json.dumps(results(reported)))
        return self.database.run(self.tasks._mark_sync_complete(reported, **json.loads(json.dumps(self.body))))


@pytest.fixture
def a_shop(sync_tasks, handlers, schemas, shopify, database, monkeypatch):
    def make(platform=SHOPIFY):
        return Shop(
            platform,
            sync_tasks=sync_tasks,
            handlers=handlers,
            schemas=schemas,
            client=shopify,
            database=database,
            monkeypatch=monkeypatch,
        )

    return make


@pytest.fixture
def shop(a_shop):
    """A Shopify store with five products, all linked: three pages, so it is synced in chunks."""
    shop = a_shop()
    for number in "12345":
        shop.items[number] = {f"{number}0": f"SKU-{number}"}
        shop.linked(f"SKU-{number}", number, f"{number}0")
    return shop


def many(first, last, prefix=""):
    """Store items `first` to `last`, a variant each: {product id: {variant id: SKU}}."""
    return {f"{prefix}{n}": {f"{prefix}{n}0": f"SKU-{n}"} for n in range(first, last + 1)}


def with_linked_items(shop, items):
    shop.items = dict(items)
    for item, variants in items.items():
        shop.linked(next(iter(variants.values())), item, *variants)
    return shop


# =====================================================================
# BUG-655: a sync in chunks unlinks what the store no longer has
# =====================================================================


class TestAStoreSyncedInChunks:
    def test_a_product_deleted_from_the_store_is_unlinked(self, shop):
        del shop.items["2"], shop.items["4"]

        ended = shop.sync()

        assert (ended["success"], ended["chunks_total"], ended["total_deleted"]) == (True, 2, 2)
        assert shop.links() == {("1", "10"): "SKU-1", ("3", "30"): "SKU-3", ("5", "50"): "SKU-5"}
        assert shop.links(on=False) == {("2", "20"): "SKU-2", ("4", "40"): "SKU-4"}
        assert (shop.log.success, shop.log.products_deleted, shop.log.error_details) == (True, 2, None)
        assert shop.state == ("idle", None)
        assert shop.skus() == {f"SKU-{n}" for n in "12345"}  # the merchant's products stay

    def test_a_variant_its_product_no_longer_has_is_unlinked(self, shop):
        shop.linked("SKU-6", "6", "60", "61")
        shop.items["6"] = {"61": "SKU-6"}

        assert shop.sync()["total_deleted"] == 1

        assert shop.links(on=False) == {("6", "60"): "SKU-6"}
        assert ("6", "61") in shop.links()

    @pytest.mark.parametrize("chunk_size", [2, 100], ids=["chunks", "one-pass"])
    @pytest.mark.parametrize(
        ("answered", "says_they_are_all"),
        [({}, True), ({"10": "SKU-1", "11": "B", "12": "C"}, False)],
        ids=["none", "not-said-to-be-all"],
    )
    def test_an_answer_that_may_lack_variants_unlinks_none(
        self, shop, sync_tasks, monkeypatch, answered, says_they_are_all, chunk_size
    ):
        """Every Shopify product has a variant, and a product can have more than one page holds."""
        monkeypatch.setattr(sync_tasks, "CHUNK_SIZE", chunk_size)
        shop.linked("SKU-9", "1", "19")
        shop.items["1"] = answered
        shop.says_they_are_all = says_they_are_all

        assert shop.sync()["success"] is True

        assert ("1", "19") in shop.links()
        assert shop.links(on=False) == {}

    @pytest.mark.parametrize("chunk_size", [2, 100], ids=["chunks", "one-pass"])
    def test_a_product_with_more_than_250_variants_loses_the_one_it_dropped(
        self, shop, sync_tasks, monkeypatch, chunk_size
    ):
        """BUG-656: a product with as many as one page holds never lost a link."""
        monkeypatch.setattr(sync_tasks, "CHUNK_SIZE", chunk_size)
        still_there = [f"6-{number}" for number in range(1, 261)]
        shop.linked("SKU-6", "6", *still_there, "6-dropped")
        shop.items["6"] = dict.fromkeys(still_there, "SKU-6")

        assert shop.sync()["success"] is True

        assert shop.links(on=False) == {("6", "6-dropped"): "SKU-6"}
        assert {variant for item, variant in shop.links() if item == "6"} == set(still_there)

    def test_a_product_in_the_store_that_is_skipped_stays_linked(self, shop):
        """The store has it; that its new variant's SKU is taken is another matter."""
        shop.items["1"] = {"10": "SKU-1"}
        shop.items["6"] = {"60": "SKU-2"}  # a second item with the SKU of product 2
        shop.linked("OLD-6", "6", "69")
        shop.items["7"] = {"70": "SKU-2"}

        shop.sync()

        assert shop.links(on=False) == {("6", "69"): "OLD-6"}  # its variant is gone, by the store's own answer
        assert {("1", "10"), ("2", "20")} <= set(shop.links())

    def test_a_sync_without_missing_products_sends_what_it_always_sent(self, shop):
        """During a deploy, a worker that still runs the old code takes the tasks of such a sync."""
        assert shop.sync()["success"] is True

        assert set(shop.body) == {"integration_id", "user_id", "total_chunks", "sync_log_id"}
        assert {key for chunk in shop.chunks for key in chunk} == {"integration_id", "user_id", "cursor", "limit"}

    def test_a_listing_without_product_ids_is_no_evidence(self, shop, monkeypatch):
        async def pages(_client, **kwargs):
            return [None, "after-2"]

        monkeypatch.setattr(shop, "_list_pages", pages)
        del shop.items["5"]

        assert shop.sync()["total_deleted"] == 0
        assert ("5", "50") in shop.links()


class TestASyncInChunksThatDidNotStoreEverything:
    """It unlinks nothing: the next one finds out what is gone."""

    @pytest.mark.parametrize(
        "failed_chunk",
        [{"success": False, "cursor": None, "error": RECONNECT}, {"success": False, "error": "Integration not found"}],
        ids=["the-store-refused-a-page", "paused-meanwhile"],
    )
    def test_a_failed_chunk(self, shop, failed_chunk):
        del shop.items["2"]
        shop.linked("SKU-6", "1", "19")  # a variant that product 1 no longer has

        ended = shop.sync(results=lambda results: [*results[:-1], failed_chunk])

        assert (ended["success"], ended["total_deleted"]) == (False, 0)
        assert shop.links(on=False) == {}

    def test_no_product_could_be_saved(self, shop, handlers, monkeypatch):
        async def refused(self, integration, external_product):
            raise RuntimeError("the database refuses it")

        monkeypatch.setattr(handlers.ProductSyncHandler, "upsert_product", refused)
        del shop.items["2"]

        ended = shop.sync()

        assert (ended["success"], ended["total_deleted"]) == (False, 0)
        assert shop.state == ("error", handlers.NOTHING_SAVED_MESSAGE)
        assert shop.links(on=False) == {}

    def test_a_newer_sync_is_running(self, shop):
        del shop.items["2"]

        def another_starts():
            shop.database.a_sync_log(shop.store.integration, started_minutes_ago=-1)

        assert shop.sync(then=another_starts)["total_deleted"] == 0
        assert shop.links(on=False) == {}


class TestTooManyMissingFromAStoreSyncedInChunks:
    """The one-pass sync's rule, counted over the whole store."""

    def test_nothing_is_unlinked_and_the_sync_says_so(self, a_shop):
        shop = with_linked_items(a_shop(), many(1, 21))
        shop.items = many(1, 9) | many(30, 31)  # 12 of 21 gone, two new

        ended = shop.sync()

        assert (ended["success"], ended["total_deleted"], ended["total_created"]) == (False, 0, 2)
        assert shop.state == ("error", refusal(12, 23))  # the new ones are linked by now
        assert (shop.log.success, shop.log.error_details) == (False, refusal(12, 23))
        assert shop.links(on=False) == {}
        assert ("30", "300") in shop.links()  # the pages are stored, as in one pass

    def test_ten_or_a_minority_are_unlinked(self, a_shop):
        shop = with_linked_items(a_shop(), many(1, 13))
        shop.items = many(11, 13)

        assert shop.sync()["total_deleted"] == 10

    def test_variants_that_are_gone_count_too(self, a_shop):
        """Six products deleted, and six that lost a variant: neither alone would be too many."""
        shop = with_linked_items(a_shop(), many(1, 12))
        for number in range(7, 13):
            shop.linked(f"L-{number}", str(number), f"{number}9")
        shop.items = many(7, 12)

        assert shop.sync()["success"] is False

        assert shop.state == ("error", refusal(12, 18))
        assert shop.links(on=False) == {}


class TestLinksFromBeforeTheVariantsHadTheirOwn:
    """Migration cbc9741ade41 gave them the product's id as the variant's. The sync links the variants."""

    @pytest.fixture(params=["chunks", "one-pass"])
    def old_shop(self, a_shop, sync_tasks, monkeypatch, request):
        shop = a_shop()
        if request.param == "one-pass":
            monkeypatch.setattr(sync_tasks, "CHUNK_SIZE", 100)
        for number in range(1, 15):
            shop.linked(f"SKU-{number}", str(number), str(number))
        shop.items = many(1, 14)
        return shop

    def test_they_are_turned_off_and_are_not_missing(self, old_shop):
        """One product was deleted. The one-pass sync counted the 13 old links as missing too, and refused."""
        del old_shop.items["14"]

        assert old_shop.sync()["success"] is True

        assert old_shop.links() == {(str(n), f"{n}0"): f"SKU-{n}" for n in range(1, 14)}
        assert old_shop.links(on=False) == {(str(n), str(n)): f"SKU-{n}" for n in range(1, 15)}

    def test_they_do_not_make_the_store_look_larger(self, old_shop):
        old_shop.items = many(12, 14)

        assert old_shop.sync()["success"] is False

        assert old_shop.state == ("error", refusal(11, 14))
        assert ("1", "1") in old_shop.links()

    def test_a_product_that_could_not_be_stored_keeps_its_old_link(self, old_shop, handlers, monkeypatch):
        """The link that replaces it was not written."""
        upsert_product = handlers.ProductSyncHandler.upsert_product

        async def not_the_first(self, integration, external_product):
            if external_product.id == "1":
                raise RuntimeError("the database refuses it")
            return await upsert_product(self, integration, external_product)

        monkeypatch.setattr(handlers.ProductSyncHandler, "upsert_product", not_the_first)

        assert old_shop.sync()["success"] is True

        assert ("1", "1") in old_shop.links()
        assert ("2", "2") not in old_shop.links()


# =====================================================================
# A link made or changed while the sync ran is not missing
# =====================================================================


class TestAProductLinkedWhileTheSyncRan:
    def test_stays_linked_by_a_sync_in_chunks(self, shop, database):
        del shop.items["2"]

        def a_product_is_created():
            database.run(shop.a_webhook_links("NEW", "99", "990")())

        ended = shop.sync(then=a_product_is_created)

        assert ended["total_deleted"] == 1
        assert ("99", "990") in shop.links()
        assert shop.links(on=False) == {("2", "20"): "SKU-2"}

    def test_and_one_the_listing_just_missed(self, shop):
        """It is linked, and not on the list: the chord's body must not take it for missing."""
        shop.while_listing = shop.a_webhook_links("NEW", "99", "990")

        ended = shop.sync()

        assert shop.body["missing_products"] == ["99"]
        assert (ended["success"], ended["total_deleted"]) == (True, 0)
        assert ("99", "990") in shop.links()

    @pytest.mark.parametrize("platform", [SHOPIFY, WOOCOMMERCE])
    def test_stays_linked_by_a_sync_in_one_pass(self, a_shop, platform):
        shop = a_shop(platform)
        shop.items = {"1": {"10": "SKU-1"}, "2": {"20": "SKU-2"}}
        for number in "123":
            shop.linked(f"SKU-{number}", number, f"{number}0")
        shop.while_fetching = shop.a_webhook_links("NEW", "99", "990")

        ended = shop.sync()

        assert (ended["mode"], ended["deleted"]) == ("single_pass", 1)
        assert ("99", "990") in shop.links()
        assert shop.links(on=False) == {("3", "30"): "SKU-3"}


# =====================================================================
# BUG-666: WooCommerce's pages are numbered, and products move between them
# =====================================================================


class WooShop(Shop):
    """
    A WooCommerce store behind the app's own client: this is its REST API. Two products to a page,
    whatever is asked for; `items` as in Shop, but no variants: the product list has only their ids.
    """

    def __init__(self, *, handlers, **harness):
        super().__init__(WOOCOMMERCE, handlers=handlers, **harness)
        self.handlers = handlers
        self.status: dict[str, str] = {}  # of the products that are not published
        self.asked_for_page = {}  # page number -> what happens to the store before that page is answered
        self.while_asked = None  # an async function, run before the store answers about missing products
        self.failure: Exception | None = None  # what that request fails with

    def _connect(self):
        woocommerce = importlib.import_module("services.integration.woocommerce_service")
        shop = self

        class Api:
            def __init__(self, *_args, **_options):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc_info):
                return False

            async def get(self, url, auth, params=None):
                assert auth == ("ck_1", "cs_1")
                return await shop._answer(url.removeprefix("https://shop.example.com/wp-json/wc/v3/"), params)

        self.monkeypatch.setattr(self.handlers, "decrypt_token", lambda ciphertext: "ck_1:cs_1")
        self.monkeypatch.setattr(woocommerce, "RetryableClient", Api)
        self.monkeypatch.setitem(self.handler_services, WOOCOMMERCE, woocommerce.WooCommerceService())

    async def _answer(self, path, params):
        if path == "data/currencies/current":
            return httpx.Response(200, json={})
        assert path == "products"
        assert "status" not in params  # every status, which for WooCommerce is every one but the trash
        include = params["include"].split(",") if "include" in params else None
        if include is None:
            self.asked_for_page.pop(params["page"], lambda: None)()
        else:
            self.asked.append(include)
            if self.while_asked:
                await self.while_asked()
            if self.failure:
                raise self.failure
        listed = [
            item for item in self.items if self.status.get(item) != "trash" and (include is None or item in include)
        ]
        page = listed[2 * (params["page"] - 1) : 2 * params["page"]]
        return httpx.Response(
            200,
            json=[
                {"id": int(item), "name": f"Item {item}", "price": "12.00", "sku": f"SKU-{item}", "variations": []}
                for item in page
            ],
            headers={"X-WP-TotalPages": str((len(listed) + 1) // 2), "X-WP-Total": str(len(listed))},
        )

    def remove(self, *items):
        for item in items:
            del self.items[item]

    def prices(self) -> dict:
        """{product id: the store's price, as the last sync stored it on the link} of the links that are on."""
        links = self.database.links(self.store.integration)
        return {link.external_product_id: link.external_price for link in links if link.sync_enabled}


def simple(first, last):
    """WooCommerce products `first` to `last`, without variants."""
    return {str(number): {None: f"SKU-{number}"} for number in range(first, last + 1)}


@pytest.fixture
def woo(sync_tasks, handlers, schemas, shopify, database, monkeypatch):
    """woo(n): a WooCommerce store with products 1 to n, all linked."""

    def make(number):
        shop = WooShop(
            sync_tasks=sync_tasks,
            handlers=handlers,
            schemas=schemas,
            client=shopify,
            database=database,
            monkeypatch=monkeypatch,
        )
        return with_linked_items(shop, simple(1, number))

    return make


def cannot_be_saved(handlers, monkeypatch, product_id):
    upsert = handlers.ProductSyncHandler.upsert_product

    async def upsert_product(self, integration, external_product):
        if external_product.id == product_id:
            raise RuntimeError("the database refuses it")
        return await upsert(self, integration, external_product)

    monkeypatch.setattr(handlers.ProductSyncHandler, "upsert_product", upsert_product)


class TestAWooCommerceProductOnNoneOfThePages:
    def test_the_one_behind_a_deleted_product_keeps_its_link_and_gets_its_price(self, woo):
        """Page 1 had 1 and 2. Then 1 and 4 are deleted: 3 moves up to page 1, and page 2 has only 5."""
        shop = woo(5)
        shop.asked_for_page[2] = lambda: shop.remove("1", "4")

        ended = shop.sync()

        assert shop.asked == [["3", "4"]]
        assert (ended["success"], ended["updated"], ended["deleted"]) == (True, 4, 1)
        assert shop.prices() == {"1": 12.0, "2": 12.0, "3": 12.0, "5": 12.0}
        assert shop.links(on=False) == {("4", None): "SKU-4"}
        assert shop.state == ("idle", None)

        # Product 1 was there when its page was read: the next sync finds it gone
        assert shop.sync()["deleted"] == 1
        assert shop.asked[1:] == [["1"]]
        assert set(shop.prices()) == {"2", "3", "5"}

    def test_nothing_is_asked_when_no_product_is_missing(self, woo):
        shop = woo(5)
        shop.asked_for_page[2] = lambda: shop.items.update(simple(6, 6))

        assert shop.sync()["success"] is True

        assert shop.asked == []
        assert set(shop.prices()) == {"1", "2", "3", "4", "5", "6"}

    def test_a_shopify_store_is_not_asked(self, a_shop):
        """Its products are read by cursor: none moves to a page that was read."""
        shop = with_linked_items(a_shop(SHOPIFY), many(1, 3))
        shop.items = many(1, 2)

        ended = shop.sync()

        assert (ended["mode"], ended["deleted"], shop.asked) == ("single_pass", 1, [])

    def test_what_the_list_leaves_out_stays_missing(self, woo):
        """
        The question has the list's own filter. A product in the trash is in neither answer. A draft is in
        both, so one that moved keeps its link like a draft on any page.
        """
        shop = woo(5)

        def page_1_was_read():
            shop.remove("1")
            shop.status |= {"3": "draft", "4": "trash"}

        shop.asked_for_page[2] = page_1_was_read

        assert shop.sync()["deleted"] == 1

        assert shop.asked == [["3", "4"]]
        assert set(shop.links(on=False)) == {("4", None)}

    def test_a_missing_variant_of_a_product_on_a_page_is_not_asked_about(self, a_shop):
        """The store has answered that."""
        shop = with_linked_items(a_shop(WOOCOMMERCE), many(1, 3))
        shop.linked("OLD-1", "1", "19")

        assert shop.sync()["deleted"] == 1

        assert (shop.asked, shop.links(on=False)) == ([], {("1", "19"): "OLD-1"})

    def test_links_from_before_are_asked_about_once_for_each_product(self, woo):
        """Migration cbc9741ade41 gave a link its product's id as the variant's."""
        shop = woo(2)
        shop.linked("SKU-3", "3", "3")
        shop.linked("SKU-4", "4", "4", None)
        shop.items |= simple(3, 5)
        shop.asked_for_page[2] = lambda: shop.remove("1", "4")

        assert shop.sync()["success"] is True

        assert shop.asked == [["3", "4"]]
        assert set(shop.links()) == {("1", None), ("2", None), ("3", None), ("5", None)}
        assert set(shop.links(on=False)) == {("3", "3"), ("4", "4"), ("4", None)}

    def test_one_that_cannot_be_saved_keeps_its_link(self, woo, handlers, monkeypatch):
        """The store has it: as with one on a page."""
        shop = woo(5)
        shop.asked_for_page[2] = lambda: shop.remove("1", "4")
        cannot_be_saved(handlers, monkeypatch, "3")

        ended = shop.sync()

        assert (ended["success"], ended["skipped"]) == (True, {"not_saved": 1})
        assert set(shop.links(on=False)) == {("4", None)}

    def test_a_sync_that_saves_none_of_them_and_nothing_else_fails(self, woo, handlers, monkeypatch):
        """
        The products on the pages have the SKUs of others of the merchant, and are left out. Such a sync
        unlinks nothing, as one that could save none of the products on its pages.
        """
        shop = woo(0)
        for number in "124":
            shop.linked(f"SKU-{number}", number)  # to nothing
        shop.linked("SKU-3", "3", None)
        shop.linked("SKU-9", "9", None)
        shop.items = simple(1, 4)
        shop.asked_for_page[2] = lambda: shop.remove("1")
        cannot_be_saved(handlers, monkeypatch, "3")

        assert shop.sync()["success"] is False

        assert shop.asked == [["3", "9"]]
        assert shop.state == ("error", handlers.NOTHING_SAVED_MESSAGE)
        assert shop.links(on=False) == {}

    def test_a_product_linked_while_the_store_is_asked_stays_linked(self, woo):
        shop = woo(3)
        shop.remove("3")
        shop.while_asked = shop.a_webhook_links("NEW", "99", None)

        assert shop.sync()["deleted"] == 1

        assert set(shop.prices()) == {"1", "2", "99"}

    @pytest.mark.parametrize(
        ("failure", "recorded"),
        [
            (httpx.ConnectError("no"), (IntegrationStatus.ACTIVE, FETCH_FAILED, "error")),
            (
                httpx.HTTPStatusError("no", request=None, response=httpx.Response(401)),
                (IntegrationStatus.ERROR, RECONNECT, "idle"),
            ),
        ],
        ids=["unreachable", "keys-refused"],
    )
    def test_a_store_that_does_not_answer_fails_the_sync_as_a_page_does(self, woo, database, failure, recorded):
        shop = woo(5)
        shop.asked_for_page[2] = lambda: shop.remove("1", "4")
        shop.failure = failure

        assert shop.sync()["success"] is False

        assert state_of(database, shop.store) == recorded
        assert shop.log.success is False
        assert shop.links(on=False) == {}


class TestTheMassUnlinkGuardOfAWooCommerceStore:
    def test_it_counts_what_is_missing_after_the_store_was_asked(self, woo):
        """
        Ten products on the pages read are deleted, and six behind them: 16 of 30 are on none of the
        pages, more than half. Ten of those only moved.
        """
        shop = woo(30)
        shop.asked_for_page[6] = lambda: shop.remove(*simple(1, 10), *simple(25, 30))

        assert shop.sync()["success"] is True

        assert sorted(shop.asked[0], key=int) == list(simple(11, 20) | simple(25, 30))
        assert set(shop.links(on=False)) == {(item, None) for item in simple(25, 30)}

    @pytest.mark.parametrize(("gone", "questions"), [(100, 1), (101, 0)])
    def test_it_comes_first_when_more_are_missing_than_one_request_asks_about(self, woo, gone, questions):
        """A store that replaced its products: a sync that is refused does not ask about hundreds of them."""
        shop = woo(gone)
        shop.items = simple(1001, 1001)

        assert shop.sync()["success"] is False

        assert len(shop.asked) == questions
        assert shop.state == ("error", refusal(gone, gone + 1))
        assert shop.links(on=False) == {}

    def test_the_number_the_merchant_confirmed_holds_when_another_product_moved(self, woo):
        """103 are gone, as confirmed. Product 1 is deleted while the sync runs, and hides product 3."""
        shop = woo(106)
        shop.items = simple(1, 3)
        shop.asked_for_page[2] = lambda: shop.remove("1")

        ended = shop.sync(confirm_missing=103)

        assert (ended["success"], ended["deleted"]) == (True, 103)
        assert [len(ids) for ids in shop.asked] == [100, 4]
        assert set(shop.prices()) == {"1", "2", "3"}

    def test_more_than_the_merchant_confirmed_are_still_missing(self, woo):
        shop = woo(106)
        shop.items = simple(1, 2)

        assert shop.sync(confirm_missing=103)["success"] is False

        assert shop.state == ("error", refusal(104, 106))
        assert shop.links(on=False) == {}


# =====================================================================
# BUG-574: the merchant says that the products are gone
# =====================================================================


IN_CHUNKS_AND_IN_ONE_PASS = pytest.mark.parametrize("platform", [SHOPIFY, WOOCOMMERCE], ids=["chunks", "one-pass"])


@IN_CHUNKS_AND_IN_ONE_PASS
class TestAProductWithManyVariantsAmongThoseMissing:
    """The guard counts products too: one can have 2,048 variants, more than hundreds with one (2026-12-24)."""

    def with_a_big_product(self, shop, others):
        big = {"big": {f"b{number}": f"BIG-{number}" for number in range(40)}}
        with_linked_items(shop, many(1, others) | big | {"y": {"y0": "Y"}, "z": {"z0": "Z"}})
        for number in range(1, others + 1):
            del shop.items[str(number)]
        return shop

    def test_it_does_not_hide_that_most_products_are(self, a_shop, platform):
        shop = self.with_a_big_product(a_shop(platform), 12)

        assert shop.sync()["success"] is False

        assert shop.state == ("error", refusal(12, 54))
        assert shop.links(on=False) == {}

        assert shop.sync(confirm_missing=12)["success"] is True  # the number the page offers to confirm
        assert len(shop.links(on=False)) == 12

    def test_one_that_only_lost_a_variant_is_still_there(self, a_shop, platform):
        three_each = {str(n): {f"{n}{size}": f"SKU-{n}{size}" for size in "sml"} for n in range(1, 14)}
        shop = with_linked_items(a_shop(platform), three_each)
        for number in range(1, 13):
            del shop.items[str(number)][f"{number}l"]

        assert shop.sync()["success"] is True

        assert len(shop.links(on=False)) == 12

    def test_ten_are_unlinked_as_before(self, a_shop, platform):
        shop = self.with_a_big_product(a_shop(platform), 10)

        assert shop.sync()["success"] is True

        assert len(shop.links(on=False)) == 10


def a_replaced_store(shop, number=12):
    """Every product of the store deleted and made again, with the same SKUs: new ids."""
    with_linked_items(shop, many(1, number))
    shop.items = many(1, number, prefix="new-")
    return shop


@IN_CHUNKS_AND_IN_ONE_PASS
class TestAStoreThatReplacedItsProducts:
    def test_syncs_again_once_the_merchant_confirms(self, a_shop, platform):
        shop = a_replaced_store(a_shop(platform))

        assert shop.sync()["success"] is False
        assert shop.state == ("error", refusal(12, 12))
        assert shop.links() == {(str(n), f"{n}0"): f"SKU-{n}" for n in range(1, 13)}

        ended = shop.sync(confirm_missing=12)

        assert ended["success"] is True
        # The merchant's products, with their prices, rules and history, belong to the new items
        assert shop.links() == {(f"new-{n}", f"new-{n}0"): f"SKU-{n}" for n in range(1, 13)}
        assert set(shop.links(on=False)) == {(str(n), f"{n}0") for n in range(1, 13)}
        assert shop.skus() == {f"SKU-{n}" for n in range(1, 13)}
        assert (shop.log.success, shop.log.products_deleted, shop.log.products_updated) == (True, 12, 12)
        assert shop.log.error_details is None  # nothing was skipped in the end
        assert shop.state == ("idle", None)

    def test_a_sync_after_that_is_an_ordinary_one(self, a_shop, platform):
        shop = a_replaced_store(a_shop(platform))
        shop.sync(confirm_missing=12)
        before = shop.links()

        assert shop.sync()["success"] is True

        assert shop.links() == before
        assert shop.log.products_deleted == 0

    def test_more_are_missing_than_the_merchant_said(self, a_shop, platform):
        shop = a_replaced_store(a_shop(platform))

        assert shop.sync(confirm_missing=11)["success"] is False

        assert shop.state == ("error", refusal(12, 12))
        assert shop.links(on=False) == {}
        assert not any("links_replacements" in chunk for chunk in shop.chunks)

    def test_more_have_gone_since_the_merchant_said(self, a_shop, platform):
        """Fifteen products were missing. By now eleven variants of another one are, too."""
        many_variants = {f"b{number}": f"BIG-{number}" for number in range(12)}
        shop = with_linked_items(a_shop(platform), many(1, 15) | {"big": many_variants, "z": {"z0": "Z"}})
        shop.items = {"big": many_variants, "z": {"z0": "Z"}, "new": {"new0": "NEW"}}
        assert shop.sync()["success"] is False
        shop.items["big"] = {"b0": "BIG-0"}

        shop.sync(confirm_missing=15)

        assert len(shop.links(on=False)) <= 15

    def test_the_merchants_other_products_keep_out_of_it(self, a_shop, platform, database):
        """Unlinked by the merchant, added by hand, or linked to another store: a sync links none of them."""
        shop = a_replaced_store(a_shop(platform))
        other = a_shop(platform)
        other.store.user_id = shop.store.user_id
        other.linked("ELSEWHERE", "e", "e0")
        database.a_product(shop.store, "BY-HAND")
        shop.items |= {"x": {"x0": "BY-HAND"}, "y": {"y0": "ELSEWHERE"}}

        ended = shop.sync(confirm_missing=12)

        assert ended["success"] is True
        assert {item for item, _ in shop.links()} == {f"new-{n}" for n in range(1, 13)}
        assert "Skipped 2 store products." in shop.log.error_details

    def test_an_item_that_cannot_take_a_place_is_counted_once(self, a_shop, platform):
        """Two of the new items have the same SKU: the second one is still refused, and said so once."""
        shop = a_replaced_store(a_shop(platform))
        shop.items["twin"] = {"twin0": "SKU-1"}

        assert shop.sync(confirm_missing=12)["success"] is True

        assert shop.links()[("new-1", "new-10")] == "SKU-1"
        assert not any(item == "twin" for item, _ in shop.links())
        assert shop.log.error_details == "Skipped 1 store product. SKU also used by another item of the store: 1."

    def test_an_item_with_its_sku_in_other_letters_takes_a_place_too(self, a_shop, platform):
        """BUG-676: it got a product of its own, and the merchant's was left without a store."""
        shop = a_replaced_store(a_shop(platform))
        shop.items["new-1"] = {"new-10": " sku-1"}

        assert shop.sync(confirm_missing=12)["success"] is True

        assert shop.links() == {(f"new-{n}", f"new-{n}0"): f"SKU-{n}" for n in range(1, 13)}
        assert shop.skus() == {f"SKU-{n}" for n in range(1, 13)}
        assert shop.log.error_details is None

    @pytest.mark.parametrize("very", [1, 12], ids=["same-page", "last-page"])
    def test_but_after_the_one_with_the_very_sku(self, a_shop, platform, very):
        """The store has "sku-1" and "SKU-1" now: two products, as after any other sync."""
        shop = a_replaced_store(a_shop(platform))
        shop.items = {"twin": {"twin0": f"sku-{very}"}} | shop.items

        assert shop.sync(confirm_missing=12)["success"] is True

        links = shop.links()
        assert (links[(f"new-{very}", f"new-{very}0")], links[("twin", "twin0")]) == (f"SKU-{very}", f"sku-{very}")
        assert shop.log.error_details is None

    @pytest.mark.parametrize("gone", [0, 2])
    def test_and_not_that_of_an_item_that_is_still_there(self, a_shop, platform, gone):
        """It gets a product of its own by the same sync, whether that one unlinks anything or not."""
        shop = with_linked_items(a_shop(platform), many(1, 5))
        shop.items = many(1 + gone, 5) | {"twin": {"twin0": "sku-5"}}

        assert shop.sync(confirm_missing=12)["success"] is True

        links = shop.links()
        assert (links[("5", "50")], links[("twin", "twin0")]) == ("SKU-5", "sku-5")
        assert len(shop.links(on=False)) == gone
        assert shop.log.error_details is None

    def test_nothing_is_missing_after_all(self, a_shop, platform):
        shop = with_linked_items(a_shop(platform), many(1, 5))

        assert shop.sync(confirm_missing=12)["success"] is True

        assert shop.links(on=False) == {}
        assert not any("links_replacements" in chunk for chunk in shop.chunks)

    def test_no_item_takes_a_place_then(self, a_shop, platform):
        """One the sync before has left out stays so, and the log says it once."""
        shop = with_linked_items(a_shop(platform), many(1, 5))
        shop.items = many(2, 5) | {"new-1": {"new-10": "SKU-1"}}
        shop.sync()

        assert shop.sync(confirm_missing=12)["success"] is True

        assert not any(item == "new-1" for item, _ in shop.links())
        assert shop.log.error_details.startswith("Skipped 1 store product. SKU already used by another product")

    def test_without_the_merchants_word_no_item_takes_a_place(self, a_shop, platform):
        """The owner's decision of 2026-12-11: a routine sync links nothing by SKU."""
        shop = with_linked_items(a_shop(platform), many(1, 12))
        shop.items = many(4, 12) | {"new-1": {"new-10": "SKU-1"}}

        assert shop.sync()["success"] is True

        assert set(shop.links(on=False)) == {("1", "10"), ("2", "20"), ("3", "30")}
        assert not any(item == "new-1" for item, _ in shop.links())


class TestANewItemThatMovedWhileTheReplacementWasRead:
    def test_is_linked_by_the_next_sync(self, a_shop):
        """
        One of the new items is deleted between two pages, and the first one of page 2 moves to page 1. It has
        no link yet, so the store is not asked about it (BUG-666).
        """
        shop = a_replaced_store(a_shop(WOOCOMMERCE))

        async def page_1():
            shop.while_fetching = page_2

        async def page_2():
            del shop.items["new-1"]

        shop.while_fetching = page_1

        assert shop.sync(confirm_missing=12)["success"] is True
        assert set(shop.links()) == {(f"new-{n}", f"new-{n}0") for n in range(1, 13) if n != 3}
        assert shop.replacing is True

        assert shop.sync()["success"] is True
        assert shop.links()[("new-3", "new-30")] == "SKU-3"
        assert shop.replacing is False


@IN_CHUNKS_AND_IN_ONE_PASS
class TestTwoItemsWhoseSkusDifferOnlyInTheirLetters:
    """
    BUG-676. The merchant has added "mug-1" by hand, and the store has it twice, as "MUG-1" and "mug-1". "Fix Now"
    gave the merchant's product to the item that came first, when the two were in different chunks: the wrong one
    kept it, and got its next price.
    """

    @pytest.fixture
    def with_twins(self, a_shop, platform, database):
        def make(*in_this_order):
            shop = with_linked_items(a_shop(platform), many(1, 3))
            twins = [{f"item {sku}": {"0": sku}} for sku in in_this_order]
            shop.items = twins[0] | shop.items | twins[1]

            async def add_by_hand():
                async with database.sessions() as db:
                    db.add(Product(user_id=shop.store.user_id, name="mug-1", sku="mug-1", current_price=Decimal("9")))
                    await db.commit()

            database.run(add_by_hand())
            return shop

        return make

    @pytest.mark.parametrize("in_this_order", [("MUG-1", "mug-1"), ("mug-1", "MUG-1"), (" mug-1", "mug-1")], ids=repr)
    def test_the_merchants_product_is_that_of_the_very_sku(self, with_twins, in_this_order):
        shop = with_twins(*in_this_order)
        [other] = set(in_this_order) - {"mug-1"}

        for _ in range(2):  # the second one changes nothing
            assert shop.sync(relink=True)["success"] is True

            assert (shop.links()[("item mug-1", "0")], shop.links()[(f"item {other}", "0")]) == ("mug-1", other)
            assert shop.skus() == {"SKU-1", "SKU-2", "SKU-3", "mug-1", other}
            assert shop.log.error_details is None

    def test_a_routine_sync_leaves_both_to_it(self, with_twins, platform):
        """As when only one of the two is in the store. Its chunks are sent as before, without a word on SKUs."""
        shop = with_twins("MUG-1", "mug-1")

        assert shop.sync()["success"] is True

        assert set(shop.links()) == {("1", "10"), ("2", "20"), ("3", "30")}
        assert shop.log.error_details.startswith("Skipped 2 store products. SKU already used by another product")
        assert not any("twin_skus" in chunk for chunk in shop.chunks)

    def test_only_what_is_written_in_two_ways_is_said_to_the_chunks(self, with_twins, platform):
        shop = with_twins("MUG-1", "mug-1")
        shop.sync(relink=True)
        assert [chunk["twin_skus"] for chunk in shop.chunks] == [["MUG-1", "mug-1"]] * (3 if platform == SHOPIFY else 0)

        del shop.items["item MUG-1"]
        shop.sync(relink=True)
        assert not any("twin_skus" in chunk for chunk in shop.chunks)


@IN_CHUNKS_AND_IN_ONE_PASS
class TestAConfirmedSyncThatDidNotEnd:
    """The links of the gone products are off by then, so the next sync is not missing any product."""

    @pytest.fixture
    def cut_short(self, sync_tasks, handlers, monkeypatch):
        """
        The merchant's sync of a replaced store, up to its unlinking: then the chunks use up their
        retries, or the one pass meets its time limit.
        """

        async def the_store_is_down(*_args, **_chunk):
            raise RuntimeError("the store is down")

        async def out_of_time(*_args):
            raise SoftTimeLimitExceeded()

        def sync(shop):
            with monkeypatch.context() as patched:
                patched.setattr(sync_tasks, "_sync_chunk", the_store_is_down)
                patched.setattr(handlers.ProductSyncHandler, "_store_replacements", out_of_time)
                if shop.platform == WOOCOMMERCE:
                    assert shop.sync(confirm_missing=12)["success"] is False
                    return
                with pytest.raises(RuntimeError):
                    shop.sync(confirm_missing=12)
            # What the chord's errback queues
            of_the_sync = (shop.store.integration, shop.store.user)
            shop.database.run(sync_tasks._handle_sync_error(*of_the_sync, "ChordError", "", shop.store.log))

        return sync

    def test_the_next_sync_links_the_new_items(self, a_shop, platform, cut_short):
        shop = a_replaced_store(a_shop(platform))
        cut_short(shop)
        assert (shop.links(), len(shop.links(on=False)), shop.replacing) == ({}, 12, True)

        assert shop.sync()["success"] is True

        assert shop.links() == {(f"new-{n}", f"new-{n}0"): f"SKU-{n}" for n in range(1, 13)}
        assert shop.skus() == {f"SKU-{n}" for n in range(1, 13)}
        assert (shop.log.error_details, shop.state, shop.replacing) == (None, ("idle", None), False)

    @pytest.mark.parametrize("very", [1, 12], ids=["same-page", "last-page"])
    def test_the_next_sync_links_one_with_its_sku_in_other_letters_last(self, a_shop, platform, cut_short, very):
        """BUG-676. The item with the very SKU can come after it, on a later page too."""
        shop = a_replaced_store(a_shop(platform))
        shop.items["new-5"] = {"new-50": "sku-5"}
        cut_short(shop)
        shop.items = {"twin": {"twin0": f"sku-{very}"}} | shop.items

        assert shop.sync()["success"] is True

        links = shop.links()
        assert (links.pop(("twin", "twin0")), shop.skus()) == (
            f"sku-{very}",
            {f"SKU-{n}" for n in range(1, 13)} | {f"sku-{very}"},
        )
        assert links == {(f"new-{n}", f"new-{n}0"): f"SKU-{n}" for n in range(1, 13)}
        assert (shop.log.error_details, shop.replacing) == (None, False)

    def test_a_product_that_could_not_be_saved_is_left_for_the_sync_after_that(
        self, a_shop, platform, cut_short, handlers, monkeypatch
    ):
        shop = a_replaced_store(a_shop(platform))
        cut_short(shop)
        store_it = handlers.ProductSyncHandler.upsert_product

        async def not_the_first(self, integration, external_product):
            if external_product.id == "new-1":
                raise ValueError("not this one")
            return await store_it(self, integration, external_product)

        with monkeypatch.context() as patched:
            patched.setattr(handlers.ProductSyncHandler, "upsert_product", not_the_first)
            assert shop.sync()["success"] is True
        assert (len(shop.links()), shop.replacing) == (11, True)

        assert shop.sync()["success"] is True

        assert (len(shop.links()), shop.replacing) == (12, False)

    def test_one_that_ended_leaves_nothing_to_do(self, a_shop, platform):
        shop = a_replaced_store(a_shop(platform))

        shop.sync(confirm_missing=12)

        assert not shop.replacing
        shop.items = many(4, 12, prefix="new-") | {"newer-1": {"newer-10": "SKU-1"}}
        shop.sync()  # an ordinary one: it links nothing by SKU
        assert not any(item == "newer-1" for item, _ in shop.links())


class TestAStoreThatReturnsNoProducts:
    def test_is_not_unlinked_on_the_merchants_word_either(self, a_shop):
        """A fetch that finds nothing says nothing: a store that is really empty is disconnected."""
        shop = with_linked_items(a_shop(WOOCOMMERCE), many(1, 12))
        shop.items = {}

        assert shop.sync(confirm_missing=12)["success"] is False

        assert len(shop.links()) == 12
        assert shop.state[1].startswith(
            "The store returned no products, but 12 store items (each variant of a product is one) are linked."
        )


class TestAnUnlinkedProductOfAReplacedStore:
    @IN_CHUNKS_AND_IN_ONE_PASS
    def test_is_not_linked_again(self, a_shop, platform, database):
        """Unlinking deletes the link: nothing says the product ever lost an item of this store."""
        shop = a_replaced_store(a_shop(platform))

        async def the_merchant_unlinks():
            async with database.sessions() as db:
                link = next(link for link in await self._links(db, shop) if link.external_product_id == "1")
                await db.delete(link)
                await db.commit()

        database.run(the_merchant_unlinks())

        assert shop.sync(confirm_missing=11)["success"] is True

        assert "SKU-1" not in shop.links().values()
        assert len(shop.links()) == 11

    @IN_CHUNKS_AND_IN_ONE_PASS
    @pytest.mark.parametrize("linked_again", [False, True])
    def test_nor_when_a_variant_the_store_dropped_before_is_still_noted(self, a_shop, platform, database, linked_again):
        """
        The product had two variants. The link of the one the store dropped long ago is left, turned off.
        The merchant unlinked the other one: the product has not lost its item, unless they linked it again.
        """
        from services.integration.unlinked_items import unlink

        shop = a_shop(platform)
        shop.linked("SKU-1", "1", "10", "11")
        for number in range(2, 13):
            shop.linked(f"SKU-{number}", str(number), f"{number}0")

        async def the_merchant_unlinks():
            async with database.sessions() as db:
                links = {link.external_variant_id: link for link in await self._links(db, shop)}
                links["11"].sync_enabled = False
                await db.flush()
                of_the_item = {"product_id": links["10"].product_id, "integration_id": links["10"].integration_id}
                await unlink(db, links["10"])
                if linked_again:
                    db.add(ProductIntegrationLink(**of_the_item, external_product_id="1", external_variant_id="10"))
                await db.commit()

        database.run(the_merchant_unlinks())
        shop.items = many(1, 12, prefix="new-")

        assert shop.sync(confirm_missing=12)["success"] is True

        assert ("SKU-1" in shop.links().values()) is linked_again
        assert len(shop.links()) == (12 if linked_again else 11)

    @staticmethod
    async def _links(db, shop):
        from sqlmodel import select

        stmt = select(ProductIntegrationLink).where(
            ProductIntegrationLink.integration_id == UUID(shop.store.integration)
        )
        return (await db.execute(stmt)).scalars().all()


def test_the_integration_is_the_one_synced(shop):
    """The harness itself: a sync of the store ends on its own row and log."""
    assert shop.sync()["integration_id"] == shop.store.integration
    assert shop.database.get(Integration, shop.store.integration).products_synced == 5
