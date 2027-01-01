"""
A number with more decimal places than a column holds is refused with 422, by the name of its field (2026-12-30).

PostgreSQL's NUMERIC holds 16,383 of them. "1e-20000" as a pricing setting, a price or a cost of a product or a
competitor's price failed at the commit: 503, "A database error occurred", as a pricing rule's numbers had done
(test_r3b_pricing_rules.py). So did a recorded revenue and the price of a push with that many zeros at the end:
Field(decimal_places=2) does not count those, the column does.

main.py's application on SQLite, which takes such numbers (conftest.py).
"""

import importlib
import typing
from decimal import Decimal

import pytest
from fastapi.routing import APIRoute
from pydantic import BaseModel, ValidationError

# The first test pays for importing the whole application.
pytestmark = pytest.mark.timeout(300)

NOWHERE = "00000000-0000-4000-8000-000000000000"
SETTINGS = {
    "auto_approve_max_increase",
    "auto_approve_max_decrease",
    "auto_approve_min_confidence",
    "min_margin_percent",
    "require_approval_above_price",
}
PRODUCT = {"base_price", "cost", "min_price", "max_price", "sentiment_multiplier"}
LINK = {"product_id": NOWHERE, "competitor_id": NOWHERE, "competitor_product_name": "Rival serum"}
COUNTED = {f"{what}_{when}": 1 for what in ("sales_count", "units_sold", "revenue") for when in ("before", "after")}

# The request, what else it needs, and its numbers.
REQUESTS = {
    "the settings": ("PATCH", "/pricing/settings", {}, SETTINGS),
    "a new product": ("POST", "/products", {"name": "Serum", "base_price": 40}, PRODUCT),
    "a product": ("PATCH", f"/products/{NOWHERE}", {}, {*PRODUCT, "current_price"}),
    "a new competitor's product": ("POST", "/competitors/products/", LINK, {"match_confidence", "current_price"}),
    "a competitor's product": (
        "PATCH",
        f"/competitors/products/{NOWHERE}",
        {},
        {"match_confidence", "current_price"},
    ),
    "a recorded outcome": ("POST", f"/outcomes/{NOWHERE}/record", COUNTED, {"revenue_before", "revenue_after"}),
    "a price push": (
        "POST",
        f"/integrations/{NOWHERE}/push-price",
        {"product_link_id": NOWHERE, "new_price": 40},
        {"new_price", "compare_at_price"},
    ),
}
FIELDS = [
    pytest.param(name, field, id=f"{name}: {field}")
    for name, request in REQUESTS.items()
    for field in sorted(request[3])
]
IN_WHOLE_CENTS = ("a recorded outcome", "a price push")

# Of no column: a number that is only calculated with.
NEVER_STORED = {
    ("MockSignals", "sentiment_score"),
    ("MockSignals", "sentiment_change_24h"),
    ("MockSignals", "viral_sentiment"),
    ("CompetitorSearchRequest", "our_price"),
    ("ProspectProductRow", "price"),
}


async def send(api, merchant, name, **values):
    method, path, needed, _ = REQUESTS[name]
    return await api.request(method, f"/api/v1{path}", json={**needed, **values}, headers=merchant.headers)


@pytest.mark.parametrize(("name", "field"), FIELDS)
async def test_a_number_finer_than_its_column_is_refused_by_name(api, account, name, field):
    merchant = await account()
    too_fine = ["0.5" + "0" * 16_383, *([] if name in IN_WHOLE_CENTS else ["1e-16384"])]

    for number in too_fine:
        answer = await send(api, merchant, name, **{field: number})

        assert answer.status_code == 422, answer.text[:300]
        (error,) = answer.json()["detail"]
        assert (error["loc"], error["msg"]) == (["body", field], "Value error, Use at most 16383 decimal places")


@pytest.mark.parametrize(("name", "field"), FIELDS)
async def test_every_number_the_column_holds_is_taken_as_before(api, account, name, field):
    """The last one has as many places as the column. Not found: the request was read, and names nothing they have."""
    merchant = await account()
    finest = "0.5" + "0" * 16_382

    for number in (0.5, "0.500", finest, *([] if name in IN_WHOLE_CENTS else [5e-324, 0.30000000000000004])):
        answer = await send(api, merchant, name, **{field: number})

        stored = answer.status_code in (200, 201)
        assert stored or "not found" in answer.json()["detail"], (str(number)[:30], answer.text[:300])


def models_of(annotation, found: set) -> set:
    """The models a request's body is made of."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel) and annotation not in found:
        found.add(annotation)
        for field in annotation.model_fields.values():
            models_of(field.annotation, found)
    for part in typing.get_args(annotation):
        models_of(part, found)
    return found


def takes(model: type[BaseModel], name: str, value: str) -> bool:
    try:
        model.__pydantic_validator__.validate_assignment(model.model_construct(), name, value)
    except ValidationError as refused:
        return not any(error["loc"] == (name,) for error in refused.errors())
    return True


def test_every_number_of_a_request_that_is_stored_is_refused_when_it_is_too_fine(production):
    """For a new request: schemas.common.StoredNumbers, or a line above when nothing stores the number."""
    models: set = set()
    for route in production.routes:
        if isinstance(route, APIRoute) and route.body_field is not None:
            models_of(route.body_field.field_info.annotation, models)
    numbers = {
        (model, name)
        for model in models
        for name, field in model.model_fields.items()
        if field.annotation is Decimal or Decimal in typing.get_args(field.annotation)
    }

    taken = {(model.__name__, name) for model, name in numbers if takes(model, name, "0.5" + "0" * 16_383)}

    assert taken == NEVER_STORED
    assert len(numbers) >= 40  # of 45 on the day this was written
    assert importlib.import_module("schemas.common").MAX_DECIMAL_PLACES == 16_383
