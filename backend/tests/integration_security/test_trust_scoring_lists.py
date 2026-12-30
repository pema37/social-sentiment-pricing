"""
The trust scoring routes that take a list of texts work through it beside the event loop (BUG-669).

Until 2026-12-29 they did it on the event loop, and compared every text with every other in full: one signed-in
request with a thousand texts kept the application from answering anybody for minutes.
"""

import asyncio
import importlib
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

_REAL_ASYNC_CLIENT = httpx.AsyncClient  # before any test replaces it (see conftest.network)

MENTIONS = [
    {"mention_id": f"m{n}", "author_id": f"a{n}", "content": "Great serum", "published_at": "2026-12-01T10:00:00Z"}
    for n in range(5)
]
LISTS = pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/trust/content/analyze/batch", {"contents": [{"content_id": "c1", "text": "Great serum"}]}),
        ("/trust/campaign/detect", {"mentions": MENTIONS}),
        ("/trust/sentiment/weighted", {"mentions": MENTIONS}),
    ],
    ids=["contents", "campaign", "weighted"],
)


@pytest.fixture
def client_for(real_application_modules):
    """A client of the trust routes; `work` in place of the scoring. `events` gets each end of a transaction."""
    trust_scoring = importlib.import_module("api.v1.routes.trust_scoring")

    def make(events, work=None):
        class Session:
            async def commit(self):
                events.append("connection given back")

        application = FastAPI()
        application.include_router(trust_scoring.router)
        application.dependency_overrides = {
            importlib.import_module("core.deps").get_current_user: lambda: SimpleNamespace(id=uuid4()),
            importlib.import_module("db.session").get_session: lambda: Session(),
        }
        if work:
            application.dependency_overrides[trust_scoring.get_service] = lambda: SimpleNamespace(
                content_analyzer=SimpleNamespace(analyze=work),
                detect_campaign=work,
                calculate_trust_adjusted_sentiment=work,
            )
        return _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=application), base_url="http://test")

    return make


@LISTS
async def test_others_are_answered_while_a_list_is_worked_through(client_for, path, body):
    begun, answered = threading.Event(), threading.Event()
    in_time, events = [], []

    def work(*args, **kwargs):
        events.append("work")
        begun.set()
        in_time.append(answered.wait(60))
        raise RuntimeError("no result needed")

    async with client_for(events, work) as client:

        async def somebody_else():
            while not begun.is_set():
                await asyncio.sleep(0.01)
            response = await client.get("/openapi.json")
            answered.set()
            return response

        _, other = await asyncio.gather(client.post(path, json=body), somebody_else())

    assert other.status_code == 200
    assert in_time == [True]
    # Fifteen lists at work would hold all the connections there are, and nobody else could sign in
    assert events == ["connection given back", "work"]


@LISTS
async def test_one_list_after_the_other(client_for, path, body):
    """The analyzer compares a text with those right before it: another list's texts must not come between."""
    at_work, most = [], []

    def work(*args, **kwargs):
        at_work.append(1)
        most.append(len(at_work))
        time.sleep(0.05)
        at_work.pop()
        raise RuntimeError("no result needed")

    async with client_for([], work) as client:
        await asyncio.gather(*(client.post(path, json=body) for _ in range(4)))

    assert most == [1, 1, 1, 1]


async def test_a_list_is_refused_when_eight_wait(client_for):
    """Those that wait are held in memory, and nothing else kept an account from sending a hundred a minute."""
    path, body = "/trust/campaign/detect", {"mentions": MENTIONS}
    limiter = importlib.import_module("api.v1.routes.trust_scoring")._ONE_LIST
    done = threading.Event()

    def work(*args, **kwargs):
        done.wait(60)
        raise RuntimeError("no result needed")

    async with client_for([], work) as client:
        lists = [asyncio.create_task(client.post(path, json=body)) for _ in range(9)]
        try:
            while limiter.statistics().tasks_waiting < 8:
                await asyncio.sleep(0.01)
            refused = await client.post(path, json=body)
        finally:
            done.set()
        answers = await asyncio.gather(*lists)

    assert (refused.status_code, refused.headers["retry-after"]) == (503, "60")
    assert [answer.status_code for answer in answers] == [500] * 9  # each was worked through
    assert limiter.statistics().tasks_waiting == 0


async def test_a_mention_counts_when_the_age_of_its_author_is_given(client_for):
    """The date is a text in the request. It was compared with now as it was, and the mention left out."""
    new_account = {"username": "ben", "follower_count": 3, "account_created_at": "2026-12-20T10:00:00Z"}
    body = {
        "mentions": [{**mention, "sentiment_score": 0.5} for mention in MENTIONS],
        "author_metadata": {"a1": new_account, "a2": {"account_created_at": "2015-01-01", "is_verified": None}},
    }

    async with client_for([]) as client:
        response = await client.post("/trust/sentiment/weighted", json=body)

    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["raw"] == {"sentiment": 0.5, "mention_count": 5}
    assert answer["quality"]["filtered_count"] + sum(answer["trust_breakdown"].values()) == 5
