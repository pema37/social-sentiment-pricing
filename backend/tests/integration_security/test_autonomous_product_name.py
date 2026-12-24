"""
A run of the autonomous pipeline on one of the caller's own products is given the product's name.

A store sync creates products without a category, and the dashboard page sends a product's
category as it is: empty. The Scout was then asked to "Scan the market for product category: ."
and given our id, which means nothing to it: such a run made its 3 to 12 model calls, and none
of the agents knew what the product was (found 2026-12-23).

Checked here, through the real route module on a real session (SQLite in memory):

  * POST /autonomous/trigger and GET /autonomous/stream/{product_id} give the pipeline the name
    of the caller's own product, and the Scout's first request states it;
  * another user's product, and an id no product has, run as before, without a name;
  * an id that is not a UUID, such as the demo page's "demo-product-001", asks the database nothing;
  * a lookup that fails starts no run and costs no run of the caller's budget.
"""

import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy.exc import OperationalError

# The first test pays for importing every route module and what they import.
pytestmark = pytest.mark.timeout(300)

PREFIX = "/api/v1/integrations/autonomous"  # where conftest.make_app mounts a router
ROUTES = ["trigger", "stream"]
PIPELINE_RUNS = 5  # AI_PIPELINE_RATE_LIMIT, a minute
NAME = "The Complete Snowboard"


@pytest.fixture(scope="module")
def autonomous(real_application_modules):
    """api/v1/routes/autonomous_pipeline.py, imported the way main.py imports it."""
    return importlib.import_module("api.v1.routes.autonomous_pipeline")


@pytest_asyncio.fixture
async def shop(db, tables):
    """Two merchants with one product each, as a store sync creates it: a name, and no category."""
    merchants = []
    for number, name in enumerate([NAME, "Nobody else may read this name"]):
        user = tables.User(email=f"merchant-{number}@example.test", hashed_password="x", is_active=True)
        db.add(user)
        await db.commit()
        product = tables.Product(user_id=user.id, name=name, sku=f"SKU-{number}")
        db.add(product)
        await db.commit()
        merchants.append(SimpleNamespace(id=user.id, product_id=str(product.id)))
    return SimpleNamespace(merchant=merchants[0], other=merchants[1])


@pytest.fixture
def runs(autonomous, monkeypatch) -> list[dict]:
    """What the routes give each run of the pipeline: a stand-in takes the orchestrator's place."""
    given: list[dict] = []
    decision = autonomous.PricingDecision(
        recommended_price=120.0,
        current_price=120.0,
        change_pct=0.0,
        confidence_score=0.5,
        reasoning="Hold.",
        action="hold",
        risk_acknowledgment="",
        expected_revenue_impact="None",
    )

    async def run_pipeline(**inputs):
        given.append(inputs)
        return decision

    async def events():
        yield "data: {}\n\n"

    def run_pipeline_streaming(**inputs):
        given.append(inputs)
        return events()

    stand_in = SimpleNamespace(run_pipeline=run_pipeline, run_pipeline_streaming=run_pipeline_streaming)
    monkeypatch.setattr(autonomous, "_orchestrator", stand_in)
    return given


async def send(client, route: str, product_id: str):
    """What the dashboard page asks for a product without a category."""
    inputs = {"current_price": 120.0, "product_category": "", "cost_basis": 80.0, "margin_floor_pct": 25.0}
    if route == "trigger":
        return await client.post(f"{PREFIX}/trigger", json={"product_id": product_id, **inputs})
    return await client.get(f"{PREFIX}/stream/{product_id}", params=inputs)


@pytest.mark.parametrize("route", ROUTES)
async def test_the_pipeline_is_given_the_name_of_the_callers_product(
    autonomous, make_app, session_factory, shop, runs, route
):
    client = make_app(autonomous, session=session_factory, user=shop.merchant)

    response = await send(client, route, shop.merchant.product_id)

    assert response.status_code == 200, response.text
    assert runs == [
        {
            "product_id": shop.merchant.product_id,
            "current_price": 120.0,
            "product_category": "",
            "cost_basis": 80.0,
            "margin_floor_pct": 25.0,
            "product_name": NAME,
        }
    ]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("whose", ["another-users-product", "no-product"])
async def test_a_product_that_is_not_the_callers_runs_without_a_name(
    autonomous, make_app, session_factory, shop, runs, route, whose
):
    client = make_app(autonomous, session=session_factory, user=shop.merchant)
    product_id = shop.other.product_id if whose == "another-users-product" else str(uuid4())

    response = await send(client, route, product_id)

    assert response.status_code == 200, response.text
    assert [(run["product_id"], run["product_name"]) for run in runs] == [(product_id, None)]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("product_id", ["demo-product-001", "12345", "a" * 255])
async def test_an_id_that_is_not_a_uuid_asks_the_database_nothing(
    autonomous, make_app, untouched_db, runs, route, product_id
):
    untouched_db.commit = AsyncMock()  # before a run, to give the sign-in's connection back (BUG-722)
    client = make_app(autonomous, session=untouched_db, user=SimpleNamespace(id=uuid4()))

    response = await send(client, route, product_id)

    assert response.status_code == 200, response.text
    assert [(run["product_id"], run["product_name"]) for run in runs] == [(product_id, None)]
    assert untouched_db.used == []


@pytest.mark.parametrize("route", ROUTES)
async def test_a_lookup_that_fails_starts_no_run_and_costs_nothing(autonomous, make_app, runs, route):
    class LostDatabase:
        async def get(self, *_args, **_kwargs):
            raise OperationalError("SELECT ...", {}, Exception("the connection is lost"))

    user = SimpleNamespace(id=uuid4())
    client = make_app(autonomous, session=LostDatabase(), user=user)

    response = await send(client, route, str(uuid4()))

    assert response.status_code == 500
    assert "the connection is lost" not in response.text
    assert runs == []
    rate_limit = importlib.import_module("core.rate_limit")
    assert [rate_limit.ai_pipeline_allowed(user.id) for _ in range(PIPELINE_RUNS + 1)] == [True] * PIPELINE_RUNS + [
        False
    ]


@pytest.mark.parametrize("route", ROUTES)
async def test_the_scouts_first_request_states_the_name(
    autonomous, make_app, session_factory, shop, monkeypatch, route
):
    """The real orchestrator between the route and the model call, which fails: the run ends there."""
    ai = create_autospec(importlib.import_module("services.ai_generator").AIGeneratorService, instance=True)
    ai.supports_gemini_config.return_value = True
    ai.generate_content_with_config.side_effect = RuntimeError("no model in tests")
    monkeypatch.setattr(autonomous, "_orchestrator", autonomous.AutonomousOrchestrator(ai=ai))
    client = make_app(autonomous, session=session_factory, user=shop.merchant)

    await send(client, route, shop.merchant.product_id)

    (call,) = ai.generate_content_with_config.await_args_list
    assert call.kwargs["purpose"] == "autonomous.scout"
    assert call.kwargs["contents"].split("\n")[:3] == [
        "Scan the market for product category: not given.",
        f"Product name: {NAME}.",
        f"Product ID: {shop.merchant.product_id}.",
    ]
