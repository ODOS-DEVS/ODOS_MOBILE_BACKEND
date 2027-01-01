"""A partial vendor product update must not erase the fields it was not given.

`PATCH /api/vendor/products/{id}` is multipart, so the route cannot let FastAPI bind the model
and instead passes each `Form(...)` parameter itself. An absent multipart field arrives as
None, so passing every parameter made Pydantic record them all as explicitly SET to None — and
the controller, which trusts `model_dump(exclude_unset=True)` to tell it what changed,
faithfully wrote NULL.

The result was data loss on an everyday action. Editing only the price cleared `image_url`,
so the product lost its photograph and fell back to placeholder artwork on the storefront,
with a 200 and no warning. Measured: price 249 -> 255 and image_url -> NULL in one request.

These tests pin the property at the level it actually broke: what ends up marked as set.
"""

from __future__ import annotations

from app.schemas.vendor import VendorProductUpdate


def _as_route_builds_it(**sent) -> VendorProductUpdate:
    """Mirror the route: every form parameter, with absent ones dropped."""
    fields = {
        "name": None, "description": None, "category": None, "subcategory": None,
        "price": None, "stock": None, "image_key": None, "image_url": None,
        "negotiation_note": None, "is_returnable": None,
    }
    fields.update(sent)
    return VendorProductUpdate(**{k: v for k, v in fields.items() if v is not None})


def test_a_price_only_edit_marks_nothing_else_as_set():
    """`exclude_unset` is only meaningful if the unsent fields are genuinely unset."""
    payload = _as_route_builds_it(price=255)
    assert payload.model_dump(exclude_unset=True) == {"price": 255}


def test_image_url_is_absent_from_a_price_only_edit():
    """The specific field whose loss took the photograph off the storefront."""
    assert "image_url" not in _as_route_builds_it(price=255).model_dump(exclude_unset=True)


def test_a_stock_only_edit_does_not_touch_the_description():
    assert "description" not in _as_route_builds_it(stock=40).model_dump(exclude_unset=True)


def test_fields_that_were_sent_are_still_present():
    changed = _as_route_builds_it(price=249, stock=40).model_dump(exclude_unset=True)
    assert changed == {"price": 249, "stock": 40}


def test_an_empty_string_survives_the_filter_and_normalises_to_none():
    """Only None means "absent" to the route filter — an empty string still gets through.

    The SCHEMA then normalises "" to None, so the field arrives set-but-null. That is the
    distinction the filter has to preserve: "not mentioned" (dropped) versus "mentioned as
    empty" (kept, normalised). Pinning it because the two are one keystroke apart and only
    one of them should ever clear a column.
    """
    dumped = _as_route_builds_it(subcategory="").model_dump(exclude_unset=True)
    assert dumped == {"subcategory": None}


def test_a_full_edit_still_carries_everything():
    payload = _as_route_builds_it(
        name="Wireless Earbuds Pro", description="Bluetooth 5.3 with ANC.",
        category="Phones & Electronics", price=249, stock=40,
    )
    assert set(payload.model_dump(exclude_unset=True)) == {
        "name", "description", "category", "price", "stock"
    }


def test_the_forms_carry_every_field_a_seller_can_set():
    """A field in the schema but not in the form is dropped without a word."""
    import inspect

    from app.routes.vendor import add_vendor_product, patch_vendor_product
    from app.schemas.vendor import VendorProductCreate

    for schema, route in ((VendorProductCreate, add_vendor_product), (VendorProductUpdate, patch_vendor_product)):
        taken = set(inspect.signature(route).parameters) | {"status"}
        assert set(schema.model_fields) - {"image_urls"} <= taken, set(schema.model_fields) - taken
