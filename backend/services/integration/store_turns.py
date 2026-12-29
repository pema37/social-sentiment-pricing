# backend/services/integration/store_turns.py
"""
Turns for the pushes that keep a database connection while a store answers (BUG-726, 2026-12-24).

A request ends its transaction before it waits for a store, which gives its connection back to the
pool. The push of a price or of a product cannot: its locks, which keep two pushes of one product
apart, end with the transaction, and so would the chance to undo a price that a store refuses. The
API has 15 connections (db/session.py). Fifteen pushes to a store that takes its time left none:
every other request that needs the database waited 30 seconds and answered 503.

So at most STORE_TURNS of these pushes run at once in a process, and one that waits for its turn
keeps no connection.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from weakref import WeakKeyDictionary

from sqlalchemy.ext.asyncio import AsyncSession

STORE_TURNS = 5  # a third of the API's connections

# A semaphore belongs to one event loop, and each Celery task runs in a loop of its own.
_turns: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


@asynccontextmanager
async def store_turn(db: AsyncSession) -> AsyncIterator[None]:
    """
    A push runs inside this, from before its first lock until its transaction has ended. When it
    has to wait, the transaction that `db` is in is committed first. Never one turn inside another:
    five pushes that each wait for a second turn would wait for ever.
    """
    turns = _turns.setdefault(asyncio.get_running_loop(), asyncio.Semaphore(STORE_TURNS))
    if turns.locked():
        await db.commit()
    async with turns:
        yield
