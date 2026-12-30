"""
Every active store's webhooks are registered again once a day (BUG-645).

A store gives up on a webhook whose deliveries fail: Shopify deletes the subscription after eight
tries, about four hours, and WooCommerce disables the webhook after more than five failures in a
row. Nothing registered them again, so one longer outage of the backend ended the webhooks of
every store for good. workers/tasks/webhook_tasks.py now registers them daily, one job per store.

What a repeated registration must not do is here too: bring back the webhooks of a store its
merchant disconnected in the meantime, lose the id of a webhook the store still has, or start one
the merchant paused in WooCommerce.

The tasks, the services, the HTTP client and the database (SQLite) are real; the two stores are
the stand-ins of test_woocommerce_webhook_secret.py and test_shopify_webhook_lost_answers.py.
"""

import importlib
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from celery.exceptions import SoftTimeLimitExceeded
from celery.schedules import crontab

from .test_shopify_webhook_lost_answers import GRAPHQL_URL, SHOP, Shop
from .test_shopify_webhook_lost_answers import TOPICS as SHOPIFY_TOPICS
from .test_woocommerce_webhook_secret import CREDENTIALS, LIST, STORE, TOPICS, WooStore

pytestmark = pytest.mark.timeout(300)

LOGGERS = ("workers.tasks.webhook_tasks", "services.integration")


@pytest.fixture
def tasks(network, session_factory, monkeypatch):
    module = importlib.import_module("workers.tasks.webhook_tasks")
    monkeypatch.setattr(module, "get_task_session_maker", lambda: session_factory)
    return module


@pytest.fixture
def add(db, tables, user_id):
    """add(platform, status, ...): a stored integration, the merchant's unless told otherwise."""
    encrypt = importlib.import_module("core.encryption").encrypt_token

    async def _add(platform, status="ACTIVE", **fields):
        store = {"SHOPIFY": (SHOP, "shpat_token"), "WOOCOMMERCE": (STORE, CREDENTIALS)}[platform]
        values = {
            "user_id": user_id,
            "platform": tables.EcommercePlatform[platform],
            "status": tables.IntegrationStatus[status],
            "store_url": store[0],
            "access_token_encrypted": encrypt(store[1]),
            **fields,
        }
        integration = tables.Integration(**values)
        db.add(integration)
        await db.commit()
        return integration

    return _add


@pytest.fixture
def stored(session_factory, tables):
    """stored(id): the integration as the database has it now."""

    async def read(integration_id):
        async with session_factory() as session:
            return await session.get(tables.Integration, integration_id)

    return read


@pytest.fixture
def woo(network):
    return WooStore(network)


@pytest.fixture
def shop(network):
    shop = Shop()
    network.answer("POST", GRAPHQL_URL, shop)
    return shop


def renewed(integration, status="renewed"):
    return {"integration_id": str(integration.id), "status": status}


def lose_the_product_subscriptions(shop):
    for subscription, (topic, _address) in list(shop.subscriptions.items()):
        if topic.startswith("PRODUCTS_"):
            del shop.subscriptions[subscription]


def ids_of(shop, *addresses):
    """The ids of the shop's subscriptions, sorted: all of them, or those at an address with one of these parts."""
    return sorted(
        subscription.rsplit("/", 1)[-1]
        for subscription, (_topic, address) in shop.subscriptions.items()
        if not addresses or any(part in address for part in addresses)
    )


class TestTheDailyRun:
    async def test_queues_a_job_for_every_store_in_use(self, tasks, add, db, tables, user_id, monkeypatch):
        db.add(tables.User(id=user_id, email="merchant@example.com", hashed_password="x"))
        queued = []
        monkeypatch.setattr(tasks.renew_webhooks_of_integration, "apply_async", lambda **job: queued.append(job))
        in_use = [(await add("SHOPIFY")).id, (await add("WOOCOMMERCE")).id]
        for status in ("PAUSED", "ERROR", "DISCONNECTED"):
            await add("WOOCOMMERCE", status=status)
        await add("SHOPIFY", user_id=None, store_url="nobodys.myshopify.com")

        report = await tasks._renew_all()

        assert report == {"queued": 2}
        assert sorted(json.loads(json.dumps(job["args"]))[0] for job in queued) == sorted(str(one) for one in in_use)
        # Beat goes on sending while no worker takes a job: at most one per store waits.
        assert [job["expires"] for job in queued] == [82800, 82800]

    def test_is_on_the_schedule(self, tasks):
        app = importlib.import_module("workers.celery_app").celery_app

        entry = app.conf.beat_schedule["renew-store-webhooks"]

        assert entry["task"] == tasks.renew_all_webhooks.name
        assert entry["schedule"] == crontab(hour=5, minute=40)
        assert tasks.renew_webhooks_of_integration.name in app.tasks


class TestAWooCommerceStore:
    async def test_gets_back_the_webhooks_an_outage_disabled(self, tasks, add, stored, woo):
        integration = await add("WOOCOMMERCE")
        assert await tasks._renew(str(integration.id)) == renewed(integration)
        working = {number: dict(webhook) for number, webhook in woo.webhooks.items()}
        ids = (await stored(integration.id)).webhook_ids
        for webhook in woo.webhooks.values():
            webhook["status"] = "disabled"

        report = await tasks._renew(str(integration.id))

        assert report == renewed(integration)
        assert woo.webhooks == working  # the same ones, active, with the same secret
        assert (await stored(integration.id)).webhook_ids == ids

    async def test_one_the_merchant_paused_there_stays_paused(self, tasks, add, woo):
        integration = await add("WOOCOMMERCE")
        await tasks._renew(str(integration.id))
        [paused] = woo.sent_to(integration.id)["product.updated"]
        woo.webhooks[paused]["status"] = "paused"

        report = await tasks._renew(str(integration.id))

        assert report == renewed(integration)
        assert {webhook["topic"]: webhook["status"] for webhook in woo.webhooks.values()} == {
            "product.created": "active",
            "product.updated": "paused",
            "product.deleted": "active",
            "product.restored": "active",
        }
        [secret] = woo.secrets  # it has the secret all the same, for the day it is resumed
        assert len(secret) >= 43

    async def test_a_webhook_that_cannot_be_made_again_keeps_the_others(self, tasks, add, stored, woo, network):
        """The merchant deleted one in the store, which now has no room for another."""
        integration = await add("WOOCOMMERCE")
        await tasks._renew(str(integration.id))
        before = (await stored(integration.id)).webhook_ids
        del woo.webhooks[int(before[0])]
        network.answer("POST", f"{STORE}/wp-json/wc/v3/webhooks", httpx.Response(507))

        report = await tasks._renew(str(integration.id))

        assert report == renewed(integration, "partial")
        assert sorted((await stored(integration.id)).webhook_ids) == sorted(before)

    @pytest.mark.parametrize("answer", [httpx.ConnectError("gone"), httpx.Response(401), httpx.Response(503)])
    async def test_one_that_does_not_answer_is_no_failed_job(self, tasks, add, stored, woo, network, answer):
        integration = await add("WOOCOMMERCE", webhook_ids=["70", "71", "72"])
        network.answer(*LIST, answer)

        report = await tasks._renew(str(integration.id))

        assert report == renewed(integration, "partial")
        assert (await stored(integration.id)).webhook_ids == ["70", "71", "72"]


class TestAShopifyShop:
    async def test_gets_back_the_subscriptions_shopify_deleted(self, tasks, add, stored, shop):
        integration = await add("SHOPIFY")
        await tasks._renew(str(integration.id))
        registered = set(shop.subscriptions.values())
        assert {topic for topic, _address in registered} == set(SHOPIFY_TOPICS)
        shop.subscriptions.clear()

        report = await tasks._renew(str(integration.id))

        assert report == renewed(integration)
        assert set(shop.subscriptions.values()) == registered
        now = {subscription.rsplit("/", 1)[-1] for subscription in shop.subscriptions}
        assert set((await stored(integration.id)).webhook_ids) == now  # none of those that are gone

    async def test_outage_after_outage_only_the_ids_of_live_subscriptions_are_stored(self, tasks, add, stored, shop):
        """
        The usual outage: the product deliveries failed and their subscriptions are gone, while the
        app topics, which rarely send anything, are still there. A dead id that stays costs the
        merchant's disconnect two requests.
        """
        integration = await add("SHOPIFY")
        await tasks._renew(str(integration.id))

        for _outage in range(3):
            lose_the_product_subscriptions(shop)

            assert await tasks._renew(str(integration.id)) == renewed(integration)

            assert len(shop.subscriptions) == len(SHOPIFY_TOPICS)
            assert sorted((await stored(integration.id)).webhook_ids) == ids_of(shop)

    async def test_an_app_subscription_another_integration_made_again_is_not_kept(self, tasks, add, stored, shop):
        """
        Two accounts of one shop share its app topics. The first had made them; Shopify deleted
        everything, and the second's job ran first. The first's old ids are dead, and those the
        second has now are not the first's to delete.
        """
        first = await add("SHOPIFY")
        second = await add("SHOPIFY", user_id=uuid4())
        await tasks._renew(str(first.id))
        await tasks._renew(str(second.id))
        assert len((await stored(second.id)).webhook_ids) == len(SHOPIFY_TOPICS) - 2  # its product topics
        shop.subscriptions.clear()

        await tasks._renew(str(second.id))
        await tasks._renew(str(first.id))

        assert sorted((await stored(first.id)).webhook_ids) == ids_of(shop, f"/webhooks/shopify/{first.id}")
        assert sorted((await stored(second.id)).webhook_ids) == ids_of(
            shop, f"/webhooks/shopify/{second.id}", "/billing/webhook/"
        )

    async def test_that_has_them_all_is_left_as_it_is(self, tasks, add, stored, shop, caplog):
        """Day after day: no second subscription, no warning, and every stored id stays."""
        integration = await add("SHOPIFY")
        await tasks._renew(str(integration.id))
        subscriptions, ids = dict(shop.subscriptions), (await stored(integration.id)).webhook_ids
        assert len(ids) == len(SHOPIFY_TOPICS)

        with caplog.at_level("WARNING"):
            reports = [await tasks._renew(str(integration.id)) for _day in range(3)]

        assert reports == [renewed(integration)] * 3
        assert shop.subscriptions == subscriptions
        assert (await stored(integration.id)).webhook_ids == ids
        assert [record.getMessage() for record in caplog.records if record.name.startswith(LOGGERS)] == []

    async def test_a_topic_shopify_could_not_be_asked_about_keeps_its_id(self, tasks, add, stored, shop, network):
        integration = await add("SHOPIFY")
        await tasks._renew(str(integration.id))
        before = (await stored(integration.id)).webhook_ids

        def busy_for_updates(request):
            return httpx.Response(503) if b"PRODUCTS_UPDATE" in request.content else shop(request)

        network.answer("POST", GRAPHQL_URL, busy_for_updates)

        report = await tasks._renew(str(integration.id))

        assert report == renewed(integration, "partial")
        assert sorted((await stored(integration.id)).webhook_ids) == sorted(before)

    async def test_the_next_full_run_drops_what_a_failed_one_kept(self, tasks, add, stored, shop, network):
        """Which of the stored ids is the failed topic's is not known: all stay until every topic answers."""
        integration = await add("SHOPIFY")
        await tasks._renew(str(integration.id))
        before = set((await stored(integration.id)).webhook_ids)
        lose_the_product_subscriptions(shop)

        def busy_for_updates(request):
            return httpx.Response(503) if b"PRODUCTS_UPDATE" in request.content else shop(request)

        network.answer("POST", GRAPHQL_URL, busy_for_updates)
        assert await tasks._renew(str(integration.id)) == renewed(integration, "partial")
        assert set((await stored(integration.id)).webhook_ids) == before | set(ids_of(shop))

        network.answer("POST", GRAPHQL_URL, shop)
        assert await tasks._renew(str(integration.id)) == renewed(integration)

        assert sorted((await stored(integration.id)).webhook_ids) == ids_of(shop)
        assert len(shop.subscriptions) == len(SHOPIFY_TOPICS)


class TestAStoreThatIsNoLongerInUse:
    """Its job waited in the queue, or ran, while the merchant changed something."""

    @pytest.mark.parametrize("status", ["PAUSED", "ERROR", "DISCONNECTED"])
    async def test_is_not_asked(self, tasks, add, woo, network, status):
        integration = await add("WOOCOMMERCE", status=status)

        assert await tasks._renew(str(integration.id)) == renewed(integration, "skipped")
        assert network.sent == []

    async def test_one_that_was_deleted_is_skipped(self, tasks, add, db, woo, network):
        integration = await add("WOOCOMMERCE")
        await db.delete(integration)
        await db.commit()

        assert await tasks._renew(str(integration.id)) == renewed(integration, "skipped")
        assert network.sent == []

    @pytest.fixture
    def while_the_store_is_asked(self, monkeypatch):
        """while_the_store_is_asked(action): `action` runs as soon as the WooCommerce store has answered."""
        client = importlib.import_module("services.integration.woocommerce_service").WooCommerceService

        def arrange(action):
            real = client.register_webhooks

            async def register_webhooks(self, *args, **kwargs):
                results = await real(self, *args, **kwargs)
                await action()
                return results

            monkeypatch.setattr(client, "register_webhooks", register_webhooks)

        return arrange

    @pytest.mark.parametrize("deleted", [False, True], ids=["disconnected", "deleted"])
    async def test_one_disconnected_meanwhile_gets_nothing_back(
        self, tasks, add, stored, woo, make_app, routes, session_factory, user_id, while_the_store_is_asked, deleted
    ):
        """The disconnect deletes the webhooks it knows of; the one made since is not among them."""
        integration = await add("WOOCOMMERCE")
        await tasks._renew(str(integration.id))
        del woo.webhooks[int((await stored(integration.id)).webhook_ids[1])]
        browser = make_app(routes.crud, session=session_factory, user=SimpleNamespace(id=user_id))

        async def disconnect():
            assert len(woo.webhooks) == len(TOPICS)  # this run has made the missing one again
            for _click in range(2 if deleted else 1):
                response = await browser.delete(f"/api/v1/integrations/{integration.id}")
                assert response.status_code == 204, response.text
            assert len(woo.webhooks) == 1

        while_the_store_is_asked(disconnect)

        report = await tasks._renew(str(integration.id))

        assert report == renewed(integration, "skipped")
        assert woo.webhooks == {}
        row = await stored(integration.id)
        assert row is None if deleted else (row.status.value, row.webhook_ids) == ("disconnected", [])

    async def test_one_paused_meanwhile_keeps_them(self, tasks, add, stored, db, woo, tables, while_the_store_is_asked):
        """A pause leaves the webhooks where they are: their ids have to be stored."""
        integration = await add("WOOCOMMERCE")

        async def pause():
            integration.status = tables.IntegrationStatus.PAUSED
            db.add(integration)
            await db.commit()

        while_the_store_is_asked(pause)

        assert await tasks._renew(str(integration.id)) == renewed(integration)
        row = await stored(integration.id)
        assert row.status == tables.IntegrationStatus.PAUSED
        assert sorted(row.webhook_ids) == sorted(str(number) for number in woo.webhooks)
        assert len(row.webhook_ids) == len(TOPICS)


class TestAFailureOfItsOwn:
    async def test_credentials_that_cannot_be_read_are_logged_by_type(
        self, tasks, add, stored, tables, woo, network, caplog
    ):
        integration = await add("WOOCOMMERCE", access_token_encrypted=b"saved-under-another-key")

        with caplog.at_level("WARNING"):
            report = await tasks._renew(str(integration.id))

        assert report == renewed(integration, "failed")
        assert network.sent == []
        [line] = [record.getMessage() for record in caplog.records if record.name == LOGGERS[0]]
        assert line == f"Webhooks of integration {integration.id} not renewed: CredentialsInvalidError"
        # The store asks to be reconnected, and is left out of the next day's run (BUG-012).
        row = await stored(integration.id)
        assert row.status == tables.IntegrationStatus.ERROR
        assert row.error_message == "CREDENTIALS_INVALID_RECONNECT_REQUIRED"

    async def test_the_end_of_the_jobs_time_ends_the_job(self, tasks, add, woo, network):
        integration = await add("WOOCOMMERCE")
        network.answer(*LIST, SoftTimeLimitExceeded())

        with pytest.raises(SoftTimeLimitExceeded):
            await tasks._renew(str(integration.id))
