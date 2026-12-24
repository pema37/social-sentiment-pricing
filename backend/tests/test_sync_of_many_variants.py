"""
A store product with many variants costs a sync a few queries, not a few for each variant (2026-12-24).

A Shopify product can have 2,048 variants, and since BUG-656 a sync reads all of them. It looked for the link
of each with a query of its own, two for a new one. One step of a sync has 240 seconds for 100 products.
"""

# ruff: noqa: F811

import pytest
from sqlalchemy import event
from sqlmodel import select

from models.integration import ProductIntegrationLink
from tests.test_r2b_sync_task_outcomes import (  # noqa: F401  fixtures
    database,
    handlers,
    schemas,
    shopify,
    sync_tasks,
    tasks_use,
    unload_modules_imported_by_tests,
    worker_thread,
)
from tests.test_sync_unlinks_what_is_gone import a_shop  # noqa: F401  fixture

VARIANTS = 600


@pytest.fixture
def reads(database):
    """The SELECTs sent to the database."""
    sent: list[str] = []

    def note(_connection, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            sent.append(statement)

    event.listen(database.engine.sync_engine, "before_cursor_execute", note)
    yield sent
    event.remove(database.engine.sync_engine, "before_cursor_execute", note)


@pytest.fixture
def shirt(a_shop):
    """A store with one product, which nothing here knows yet."""
    shop = a_shop()
    shop.items = {"shirt": {f"v{n}": f"SHIRT-{n}" for n in range(VARIANTS)}}
    return shop


def test_the_first_sync_links_them_all_to_one_product(shirt, reads):
    assert shirt.sync()["success"] is True
    looked = len(reads)

    assert looked < 40
    assert shirt.links() == {("shirt", f"v{n}"): "SHIRT-0" for n in range(VARIANTS)}
    assert shirt.skus() == {"SHIRT-0"}


def test_the_next_sync_updates_them_and_links_a_new_one(shirt, reads, database):
    shirt.sync()
    shirt.items["shirt"]["new"] = "SHIRT-NEW"
    del shirt.items["shirt"]["v7"]
    reads.clear()

    ended = shirt.sync()
    looked = len(reads)

    assert ended["success"] is True
    assert looked < 40
    assert set(shirt.links()) == {("shirt", variant) for variant in shirt.items["shirt"]}
    assert len(database.products(shirt.store.user_id)) == 1


def test_variants_linked_to_two_products_stay_with_them(shirt, database):
    """The merchant's own links: a new variant joins one of the two, as before."""
    shirt.items = {"shirt": {"s": "S", "m": "M", "l": "L"}}
    shirt.linked("SMALL", "shirt", "s")
    shirt.linked("MEDIUM", "shirt", "m")

    assert shirt.sync()["success"] is True

    links = shirt.links()
    assert (links[("shirt", "s")], links[("shirt", "m")]) == ("SMALL", "MEDIUM")
    assert links[("shirt", "l")] in {"SMALL", "MEDIUM"}
    assert len(database.products(shirt.store.user_id)) == 2
    assert shirt.skus() == {"SMALL", "MEDIUM"}


def test_an_item_the_merchant_unlinked_is_left_alone_at_once(shirt, reads, database):
    """The note names the one variant that was linked. The other 599 were each looked up, by every sync."""
    from services.integration.unlinked_items import unlink  # the application's own, as `handlers` loaded it

    shirt.linked("SMALL", "shirt", "v0")

    async def the_merchant_unlinks_it():
        async with database.sessions() as db:
            await unlink(db, (await db.execute(select(ProductIntegrationLink))).scalars().one())
            await db.commit()

    database.run(the_merchant_unlinks_it())
    reads.clear()

    ended = shirt.sync()

    assert (ended["success"], ended["skipped"]) == (True, {"unlinked_by_merchant": 1})
    assert len(reads) < 40
    assert (shirt.links(), shirt.links(on=False), shirt.skus()) == ({}, {}, {"SMALL"})
