"""A request model built inside a handler must still fail with 422, never 500.

FastAPI cannot bind a Pydantic model from a multipart body, so routes taking file uploads
declare every field as `Form(...)` and assemble the model themselves. FastAPI's automatic 422
only covers models IT binds, so a `ValidationError` raised inside a handler escapes as an
unhandled exception and the caller gets "Something went wrong on our end."

Two were reachable from ordinary input and found by sending it:
  * POST /api/vendor/products with `name` as a single space -> 500, while an empty name
    correctly gave 422.
  * POST /api/orders/{id}/returns with a body missing required fields -> 500.

`app/helpers/request_models.py` re-raises as `RequestValidationError`. These tests pin the
behaviour so the next multipart route added cannot quietly reintroduce a 500.
"""

from __future__ import annotations

import pytest
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field

from app.helpers.request_models import validated, validated_from


class _Demo(BaseModel):
    name: str = Field(min_length=1)
    quantity: int = Field(ge=1)


def test_validated_raises_the_error_fastapi_turns_into_a_422():
    """Not ValidationError — that is the one that becomes a 500."""
    with pytest.raises(RequestValidationError):
        validated(_Demo, name="ok", quantity=0)


def test_validated_passes_a_good_payload_through_unchanged():
    model = validated(_Demo, name="Earbuds", quantity=2)
    assert (model.name, model.quantity) == ("Earbuds", 2)


def test_validated_reports_a_missing_field_rather_than_raising_TypeError():
    """`model(**fields)` with a field absent must not surface as a TypeError."""
    with pytest.raises(RequestValidationError):
        validated(_Demo, name="ok")


def test_validated_from_handles_a_body_that_is_not_an_object():
    """A JSON array body is a 422 about the body, not a crash about keyword arguments."""
    with pytest.raises(RequestValidationError):
        validated_from(_Demo, [])


def test_validated_from_accepts_a_well_formed_mapping():
    assert validated_from(_Demo, {"name": "Earbuds", "quantity": 1}).quantity == 1


def test_the_error_carries_the_offending_field_so_a_client_can_act_on_it():
    """A 422 that does not name the field is barely better than a 500."""
    with pytest.raises(RequestValidationError) as exc:
        validated(_Demo, name="", quantity=1)
    assert any("name" in map(str, error.get("loc", ())) for error in exc.value.errors())


def test_every_hand_built_request_model_in_a_route_goes_through_the_helper():
    """Guards the pattern itself, not just the two routes that were broken.

    A route that constructs `SomethingCreate(...)` or calls `.model_validate(...)` directly is
    the exact shape that produced both 500s. auth.py and admin.py's login handlers do the same
    thing inline with their own try/except, which is equivalent and predates this helper.
    """
    import pathlib
    import re

    routes = pathlib.Path(__file__).resolve().parent.parent / "app" / "routes"

    #: Only models built from REQUEST data. `ProductRead.model_validate(row)` and friends
    #: construct RESPONSE models from trusted database objects — a ValidationError there means
    #: the server's own data is wrong, and a 500 is the honest answer. Narrowing on the
    #: argument rather than the model name is what separates the two.
    request_sourced = re.compile(r"\.model_validate\(\s*(await\b|request\b|form_data\b|body\b|payload\b)")
    built_by_hand = re.compile(r"=\s*[A-Z]\w+(Create|Update|Upsert)\s*\($")

    offenders: list[str] = []
    for path in sorted(routes.glob("*.py")):
        for number, line in enumerate(path.read_text().splitlines(), 1):
            # The two login handlers catch ValidationError inline, a few lines below, which
            # predates this helper and is equivalent — hence the UserLogin exclusion.
            unguarded_body = (
                request_sourced.search(line)
                and "validated_from" not in line
                and "UserLogin" not in line
            )
            if built_by_hand.search(line.strip()) or unguarded_body:
                offenders.append(f"{path.name}:{number}")

    assert not offenders, (
        "These build a request model without the 422 guarantee; use "
        "app.helpers.request_models.validated(): " + ", ".join(offenders)
    )
