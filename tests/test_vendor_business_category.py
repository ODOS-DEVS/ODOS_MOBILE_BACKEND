"""The vendor's chosen category and the shopper's catalogue have to agree.

The web form used to offer eight labels compiled into the bundle, and the
catalogue carried none of them: a vendor picked "Electronics" and was filed
under a heading no shopper could browse to. These tests pin the three things
that fix requires -- the form offers the real taxonomy, a submitted slug is
stored as the catalogue's own title, and approving a vendor reopens a category
an admin had switched off.
"""

from __future__ import annotations

import pytest

from app.models.catalog import Category
from app.services.vendor_category_service import (
    MAX_SLUG_LENGTH,
    activate_business_category,
    canonical_category_title,
    list_application_categories,
    resolve_business_category,
    slugify_category,
)


@pytest.fixture
def taxonomy(db):
    """Two live categories and one an admin has switched off."""
    rows = [
        Category(
            id="category-test-hair-wigs",
            slug="test-hair-wigs",
            title="Hair & Wigs",
            subtitle="Wigs and extensions.",
            image_key="bag",
            sort_order=10,
            is_active=True,
        ),
        Category(
            id="category-test-electronics",
            slug="test-electronics",
            title="Electronics",
            subtitle="Phones and audio.",
            image_key="bag",
            sort_order=20,
            is_active=False,
        ),
        Category(
            id="category-test-gents",
            slug="test-gents",
            title="Gents",
            subtitle="Menswear.",
            image_key="bag",
            sort_order=5,
            is_active=True,
        ),
    ]
    for row in rows:
        db.add(row)
    db.flush()
    return {row.slug: row for row in rows}


def test_slugify_matches_the_slugs_already_in_the_table():
    assert slugify_category("Hair & Wigs") == "hair-wigs"
    assert slugify_category("Books & Stationery") == "books-stationery"
    assert slugify_category("  Baby  &  Toddler  ") == "baby-toddler"
    assert slugify_category("") == ""


def test_the_form_is_offered_inactive_categories_too(db, taxonomy):
    """A dormant category is exactly the one a new shop might revive."""
    offered = {c.slug for c in list_application_categories(db)}
    assert "test-electronics" in offered, "a switched-off category must still be choosable"
    assert {"test-hair-wigs", "test-gents"} <= offered


def test_the_form_is_ordered_the_way_shoppers_see_it(db, taxonomy):
    listed = [c.slug for c in list_application_categories(db)]
    assert listed.index("test-gents") < listed.index("test-hair-wigs") < listed.index(
        "test-electronics"
    ), "sort_order should drive the dropdown, not insertion order"


def test_a_posted_slug_resolves_to_its_category(db, taxonomy):
    assert resolve_business_category(db, "test-hair-wigs").title == "Hair & Wigs"


def test_a_posted_title_resolves_too(db, taxonomy):
    """The mobile app posts the label it displayed, not a slug."""
    assert resolve_business_category(db, "Hair & Wigs").slug == "test-hair-wigs"
    assert resolve_business_category(db, "hair & wigs").slug == "test-hair-wigs"


def test_an_unknown_category_resolves_to_nothing_rather_than_raising(db, taxonomy):
    assert resolve_business_category(db, "Underwater Basket Weaving") is None
    assert resolve_business_category(db, None) is None
    assert resolve_business_category(db, "   ") is None


def test_the_stored_value_is_the_catalogue_spelling(db, taxonomy):
    """What admin lists and `stores.category` read is a title, not a slug."""
    assert canonical_category_title(db, "test-hair-wigs") == "Hair & Wigs"
    assert canonical_category_title(db, "Nothing Like It") is None


def test_approving_into_a_dormant_category_reopens_it(db, taxonomy):
    assert taxonomy["test-electronics"].is_active is False

    activated = activate_business_category(db, "test-electronics")

    assert activated is not None
    assert activated.slug == "test-electronics"
    assert activated.is_active is True, "an approved shop must sit in a browsable category"


def test_an_already_live_category_is_left_alone(db, taxonomy):
    before = taxonomy["test-hair-wigs"].sort_order
    activated = activate_business_category(db, "test-hair-wigs")
    assert activated.id == "category-test-hair-wigs"
    assert activated.sort_order == before, "re-approval must not reshuffle the catalogue"


def test_a_category_the_catalogue_lacks_is_created_and_live(db, taxonomy):
    """Older clients post free text. Dropping it would file the shop nowhere."""
    created = activate_business_category(db, "Solar & Inverters")

    assert created is not None
    assert created.slug == "solar-inverters"
    assert created.title == "Solar & Inverters"
    assert created.is_active is True
    assert created.id.startswith("category-")
    assert len(created.id) <= 50
    assert created.subtitle, "subtitle is NOT NULL and shows on the shopper's screen"
    assert created.image_key, "image_key is NOT NULL and backs the category tile"


def test_a_created_category_sorts_after_the_existing_ones(db, taxonomy):
    created = activate_business_category(db, "Solar & Inverters")
    assert created.sort_order > taxonomy["test-electronics"].sort_order


def test_an_existing_slug_is_reused_rather_than_duplicated(db, taxonomy):
    """Resolution matches on slug first, so the same name cannot create a twin."""
    again = activate_business_category(db, "Test Hair Wigs")
    assert again is not None
    assert again.id == "category-test-hair-wigs", "a second 'Hair & Wigs' must not appear"


def test_a_long_title_stays_inside_both_column_limits(db, taxonomy):
    """`slug` and `id` are String(50), and the id prefixes the slug."""
    created = activate_business_category(
        db, "Industrial Refrigeration And Commercial Cold Room Installation Services"
    )
    assert created is not None
    assert len(created.slug) <= MAX_SLUG_LENGTH
    assert len(created.id) <= 50
    assert not created.slug.endswith("-"), "truncation must not leave a trailing hyphen"


def test_nothing_is_activated_for_a_blank_answer(db, taxonomy):
    assert activate_business_category(db, None) is None
    assert activate_business_category(db, "  ") is None
