"""
POST /api/v1/integrations/{id}/sync with confirm_missing (BUG-574, 2026-12-23).

A full sync unlinks nothing when most of the store's linked products are missing, and ends as
failed with their number. The merchant confirms with that number, and the route hands it to the
sync's task. tests/test_sync_unlinks_what_is_gone.py runs such syncs.

The application, the rows and the queue's stand-in are those of test_r3b_sync_a_trigger_sync.py.
"""

# ruff: noqa: F811

import pytest

from .test_r3b_sync_a_trigger_sync import (  # noqa: F401  fixtures
    SENT_WITH,
    api,
    hold,
    merchant,
    stored,
    sync_queue,
    sync_routes,
)


async def start(api, integration, **fields):
    return await api.post(f"/api/v1/integrations/{integration.id}/sync", json={"sync_type": "full", **fields})


async def test_the_number_goes_to_the_task(api, merchant, stored, sync_queue, user_id):
    shop = await merchant.store()

    response = await start(api, shop, confirm_missing=450)

    assert response.status_code == 200, response.text
    [log] = await stored.logs(shop)
    assert sync_queue.sent == [
        ([str(shop.id), str(user_id)], {"sync_log_id": str(log.id), "confirm_missing": 450}, SENT_WITH)
    ]


async def test_a_routine_sync_sends_what_it_always_sent(api, merchant, stored, sync_queue):
    """A worker that still runs the code from before the argument existed takes the task."""
    shop = await merchant.store()

    assert (await start(api, shop, confirm_missing=None)).status_code == 200

    [log] = await stored.logs(shop)
    assert [kwargs for _args, kwargs, _options in sync_queue.sent] == [{"sync_log_id": str(log.id)}]


@pytest.mark.parametrize("number", [0, -1, "all", 1.5])
async def test_only_a_number_of_products_confirms(api, merchant, stored, sync_queue, number):
    shop = await merchant.store()

    assert (await start(api, shop, confirm_missing=number)).status_code == 422

    assert sync_queue.attempts == []
    assert await stored.logs(shop) == []
