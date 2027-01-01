"""
A product's prices have an upper bound (round 3b, step small-b, 2026-12-21).

products.base_price, current_price, min_price, max_price and cost are NUMERIC(10,2)
(models/product.py): PostgreSQL refuses a value above 99,999,999.99. The request schemas of
schemas/product.py (ProductCreate, ProductUpdate) only asked for more than 0 (cost: at least 0),
so POST /products or PATCH /products/{id} with a price of 123456789 failed at the commit, and
main.py's database handler answered 503 without saying which field was wrong. Every price field
of those schemas now takes at most 99,999,999.99: pydantic answers 422 and names the field, and
the service is never called. "19.990" is still 19.99 (what is too fine: test_numbers_too_fine.py).

The CSV import (services/products/import_service.py) is the Docs session's: it checks the same
bound per row (BUG-629).

products.py is loaded from its file on the real application modules; who is signed in and the
product service are stand-ins (the service records what reached it).
"""

import importlib
import importlib.util
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import ValidationError

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

PRODUCTS_FILE = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "products.py"

LARGEST = "99999999.99"
TOO_LARGE = ["100000000", "99999999.991", "123456789", "1e12"]

CREATE_PRICES = ["base_price", "min_price", "max_price", "cost"]
UPDATE_PRICES = ["base_price", "current_price", "min_price", "max_price", "cost"]


@pytest.fixture(scope="module")
def schemas(real_application_modules):
    return importlib.import_module("schemas.product")


def create_payload(**prices) -> dict:
    return {"name": "Widget", "base_price": "19.99", **prices}


# ---------------------------------------------------------------------------
# The schemas
# ---------------------------------------------------------------------------


class TestTheSchemas:
    @pytest.mark.parametrize("field", CREATE_PRICES)
    @pytest.mark.parametrize("value", TOO_LARGE)
    def test_create_refuses_a_price_the_column_cannot_hold(self, schemas, field, value):
        with pytest.raises(ValidationError) as refused:
            schemas.ProductCreate(**create_payload(**{field: value}))

        [error] = refused.value.errors()
        assert (error["loc"], error["type"]) == ((field,), "less_than_equal")

    @pytest.mark.parametrize("field", UPDATE_PRICES)
    @pytest.mark.parametrize("value", TOO_LARGE)
    def test_update_refuses_a_price_the_column_cannot_hold(self, schemas, field, value):
        with pytest.raises(ValidationError) as refused:
            schemas.ProductUpdate(**{field: value})

        [error] = refused.value.errors()
        assert (error["loc"], error["type"]) == ((field,), "less_than_equal")

    @pytest.mark.parametrize("field", CREATE_PRICES)
    def test_create_takes_the_largest_price_and_any_decimal_places(self, schemas, field):
        assert getattr(schemas.ProductCreate(**create_payload(**{field: LARGEST})), field) == Decimal(LARGEST)
        assert getattr(schemas.ProductCreate(**create_payload(**{field: "19.990"})), field) == Decimal("19.99")

    @pytest.mark.parametrize("field", UPDATE_PRICES)
    def test_update_takes_the_largest_price_and_any_decimal_places(self, schemas, field):
        assert getattr(schemas.ProductUpdate(**{field: LARGEST}), field) == Decimal(LARGEST)
        assert getattr(schemas.ProductUpdate(**{field: "19.990"}), field) == Decimal("19.99")

    def test_the_lower_bounds_are_unchanged(self, schemas):
        with pytest.raises(ValidationError):
            schemas.ProductCreate(name="Widget", base_price="0")
        with pytest.raises(ValidationError):
            schemas.ProductUpdate(cost="-0.01")
        assert schemas.ProductUpdate(cost="0").cost == 0

    def test_the_bound_is_what_the_columns_hold(self, schemas):
        """NUMERIC(10, 2): 8 digits before the point. A column made wider must move the bound with it."""
        product = importlib.import_module("models.product").Product
        for field in UPDATE_PRICES:
            column = product.__table__.columns[field]
            assert (column.type.precision, column.type.scale) == (10, 2), field
        assert schemas.MAX_PRICE == Decimal(LARGEST)


class TestACompetitorsPrice:
    """competitor_products.current_price is NUMERIC(10, 2) too (schemas/competitor.py, 2026-12-23)."""

    @pytest.fixture(scope="class")
    def schemas(self, real_application_modules):
        return importlib.import_module("schemas.competitor")

    @staticmethod
    def of(schemas, name, price):
        required = {
            "product_id": uuid4(),
            "competitor_id": uuid4(),
            "competitor_product_name": "Widget",
            "competitor_product_url": "https://shop.example/widget",
        }
        return getattr(schemas, name)(current_price=price, **(required if name.endswith("Create") else {}))

    @pytest.mark.parametrize("name", ["CompetitorProductCreate", "CompetitorProductUpdate"])
    @pytest.mark.parametrize("value", TOO_LARGE)
    def test_a_price_the_column_cannot_hold_is_refused(self, schemas, name, value):
        with pytest.raises(ValidationError) as refused:
            self.of(schemas, name, value)

        [error] = refused.value.errors()
        assert (error["loc"], error["type"]) == (("current_price",), "less_than_equal")

    @pytest.mark.parametrize("name", ["CompetitorProductCreate", "CompetitorProductUpdate"])
    @pytest.mark.parametrize("value", [LARGEST, "0", None])
    def test_the_other_prices_are_taken_as_before(self, schemas, name, value):
        assert self.of(schemas, name, value).current_price == (None if value is None else Decimal(value))

    def test_the_bound_is_what_the_column_holds(self, real_application_modules):
        model = importlib.import_module("models.competitor_product").CompetitorProduct
        column = model.__table__.columns["current_price"]
        assert (column.type.precision, column.type.scale) == (10, 2)


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------


def as_product(user_id, **fields):
    """What ProductService returns, with the attributes ProductRead reads."""
    now = datetime.now(UTC)
    values = {
        "id": uuid4(),
        "user_id": user_id,
        "name": "Widget",
        "sku": None,
        "description": None,
        "category": None,
        "image_url": None,
        "is_active": True,
        "base_price": Decimal("19.99"),
        "current_price": Decimal("19.99"),
        "cost": None,
        "min_price": None,
        "max_price": None,
        "sentiment_multiplier": Decimal("0.2"),
        "auto_pricing_enabled": False,
        "keywords": [],
        "created_at": now,
        "updated_at": now,
    }
    values.update({key: value for key, value in fields.items() if value is not None})
    return SimpleNamespace(**values)


class NoStores:
    """The service's session as the update route uses it: the merchant has no store."""

    async def execute(self, _statement):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(all=list))


class RecordingService:
    """ProductService as the create and update routes use it: records the payload that reached it."""

    def __init__(self, user_id):
        self.user_id = user_id
        self.session = NoStores()
        self.calls: list[tuple[str, object]] = []

    async def create(self, user_id, data):
        self.calls.append(("create", data))
        return as_product(user_id, **data.model_dump())

    async def update(self, product_id, user_id, data):
        self.calls.append(("update", data))
        return as_product(user_id, id=product_id, **data.model_dump(exclude_unset=True))


@pytest.fixture(scope="module")
def products(real_application_modules):
    """products.py loaded from its file, registered in sys.modules while this file runs (pydantic
    looks up the module of a generic model such as PaginatedResponse[...] there)."""
    name = "r3b_small_b_products_routes"
    spec = importlib.util.spec_from_file_location(name, PRODUCTS_FILE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(name, None)


@pytest_asyncio.fixture
async def shop(products):
    rate_limit = importlib.import_module("core.rate_limit")
    merchant = SimpleNamespace(id=uuid4(), role="USER", email="merchant@example.com", is_active=True)
    service = RecordingService(merchant.id)

    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(
        importlib.import_module("slowapi.errors").RateLimitExceeded, rate_limit.rate_limit_exceeded_handler
    )
    app.include_router(products.router, prefix="/api/v1")
    app.dependency_overrides[products.get_current_user] = lambda: merchant
    app.dependency_overrides[products.get_product_service] = lambda: service
    rate_limit.limiter.reset()

    async with _REAL_ASYNC_CLIENT(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="https://api.actualprice.test"
    ) as client:
        yield SimpleNamespace(client=client, service=service)
    rate_limit.limiter.reset()


def refused_field(response) -> list:
    """The `loc` of each error of a 422 answer."""
    assert response.status_code == 422, response.text
    return [error["loc"] for error in response.json()["detail"]]


class TestTheRoutes:
    @pytest.mark.parametrize("field", CREATE_PRICES)
    async def test_post_answers_422_naming_the_field(self, shop, field):
        response = await shop.client.post("/api/v1/products", json=create_payload(**{field: "123456789"}))

        assert refused_field(response) == [["body", field]]
        assert shop.service.calls == []

    @pytest.mark.parametrize("field", UPDATE_PRICES)
    async def test_patch_answers_422_naming_the_field(self, shop, field):
        response = await shop.client.patch(f"/api/v1/products/{uuid4()}", json={field: 123456789})

        assert refused_field(response) == [["body", field]]
        assert shop.service.calls == []

    async def test_post_still_takes_the_largest_price(self, shop):
        response = await shop.client.post(
            "/api/v1/products", json=create_payload(base_price=LARGEST, max_price=LARGEST, cost="19.990")
        )

        assert response.status_code == 201, response.text
        [(method, data)] = shop.service.calls
        assert (method, data.base_price, data.max_price, data.cost) == (
            "create",
            Decimal(LARGEST),
            Decimal(LARGEST),
            Decimal("19.99"),
        )

    async def test_patch_still_takes_the_largest_price(self, shop):
        response = await shop.client.patch(f"/api/v1/products/{uuid4()}", json={"current_price": LARGEST})

        assert response.status_code == 200, response.text
        [(method, data)] = shop.service.calls
        assert (method, data.current_price) == ("update", Decimal(LARGEST))
