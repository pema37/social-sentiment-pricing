"""
Numbers from outside have a limit at both ends (BUG-1140).

Without one, ?page=99999999999999999999 is more than the database's integers hold. The driver refused it, and
that was answered as an outage: 503, and in production an alert each time. ?days=-1000000000 is no date at all,
a 500. With a limit each is a 422 that names the parameter.
"""

import importlib

import pytest
from pydantic import ValidationError

from tests.integration_security.test_default_rate_limit import production  # noqa: F401  a fixture

pytestmark = pytest.mark.timeout(300)  # the first test imports the whole application

# Takes any number, and answers with 100 rows at most.
CAPPED_BY_THE_ROUTE = "GET /api/v1/payments/history limit"


def open_ended(schema: dict) -> bool:
    numbers = [one for one in (schema, *schema.get("anyOf", [])) if one.get("type") in ("integer", "number")]
    return any(
        not {"minimum", "exclusiveMinimum"} & one.keys() or not {"maximum", "exclusiveMaximum"} & one.keys()
        for one in numbers
    )


def test_every_number_in_an_address_has_a_limit_at_both_ends(production):  # noqa: F811
    found = [
        f"{method.upper()} {path} {parameter['name']}"
        for path, operations in production.openapi()["paths"].items()
        for method, operation in operations.items()
        for parameter in operation.get("parameters", [])
        if open_ended(parameter["schema"])
    ]

    assert found == [CAPPED_BY_THE_ROUTE]


def test_an_event_of_the_audit_page_fits_its_row():
    event = importlib.import_module("api.v1.routes.prospect_analytics").TrackEventRequest
    columns = importlib.import_module("models.prospect_audit_event").ProspectAuditEvent.__table__.columns

    for name in ("store_url", "input_mode", "estimated_impact"):
        longest = "x" * columns[name].type.length
        assert getattr(event(event_type="page_view", **{name: longest}), name) == longest
        with pytest.raises(ValidationError, match=name):
            event(event_type="page_view", **{name: longest + "x"})

    assert event(event_type="audit_completed", products_found=2**31 - 1).products_found == 2**31 - 1
    for number in (-1, 2**31):
        with pytest.raises(ValidationError, match="products_found"):
            event(event_type="audit_completed", products_found=number)
