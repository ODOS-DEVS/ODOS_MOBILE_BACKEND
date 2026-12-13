"""Placeholder prices stop reaching shoppers, without anyone guessing a number.

Products at GH₵1 were live -- dragging store cards to "From GH₵1" and producing
-99% badges. They are unfinished forms, not deals. But GH₵1 is a real price for
a sachet and an obvious mistake for a sofa, so the floor is per category and
belongs to whoever runs it.
"""

from __future__ import annotations

import inspect

import pydantic
import pytest

from app.models.catalog import Category
from app.schemas.admin import AdminCategoryUpsert
from app.services import inventory_service


class TestWhereTheRuleLives:
    def test_the_floor_is_part_of_the_one_visibility_rule(self):
        """Anywhere else would restart the drift ODOS-01 just finished undoing."""
        src = inspect.getsource(inventory_service.customer_visible_product_filters)
        assert "_priced_below_its_category_floor" in src

    def test_the_rule_still_compiles_to_sql_mentioning_the_floor(self):
        from sqlalchemy.dialects import postgresql

        sql = str(
            inventory_service.customer_visible_product_filters().compile(
                dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
            )
        )
        assert "min_price" in sql

    def test_the_strictest_category_wins(self):
        """EXISTS, not a join: a product in several categories is hidden if any
        of them says it is too cheap, so furniture cannot sneak in under the
        groceries floor."""
        src = inspect.getsource(inventory_service._priced_below_its_category_floor)
        assert ".exists()" in src


class TestTheDefault:
    def test_a_category_starts_with_no_floor(self):
        """Turning this on must be a decision per category, never a migration
        that silently delists live products."""
        assert Category.__table__.c.min_price.nullable is True
        assert Category.__table__.c.min_price.default is None

    def test_the_admin_form_defaults_to_no_floor(self):
        assert AdminCategoryUpsert(name="Groceries").min_price is None


class TestTheAdminForm:
    def test_a_floor_can_be_set(self):
        assert AdminCategoryUpsert(name="Furniture", min_price=150).min_price == 150

    def test_zero_is_allowed_and_means_nothing_is_too_cheap(self):
        assert AdminCategoryUpsert(name="Giveaways", min_price=0).min_price == 0

    def test_a_typo_cannot_empty_a_whole_category(self):
        """10000 instead of 100 would delist everything, silently."""
        with pytest.raises(pydantic.ValidationError):
            AdminCategoryUpsert(name="Furniture", min_price=10_000)

    def test_a_negative_floor_is_refused(self):
        with pytest.raises(pydantic.ValidationError):
            AdminCategoryUpsert(name="Furniture", min_price=-1)


class TestTheReport:
    def test_setting_a_floor_is_reversible_because_the_cost_is_visible(self):
        """If the only way to learn what a floor hid is a vendor noticing their
        product gone, the feature is a trap."""
        assert hasattr(inventory_service, "products_below_their_category_floor")
        src = inspect.getsource(inventory_service.products_below_their_category_floor)
        assert "Category.min_price.isnot(None)" in src

    def test_the_report_is_reachable_and_not_swallowed_by_the_id_route(self):
        """`/categories/below-floor` must be declared before
        `/categories/{category_id}` or it never matches."""
        from app.main import app

        paths = [r.path for r in app.routes if hasattr(r, "path")]
        assert "/api/admin/categories/below-floor" in paths
        below = paths.index("/api/admin/categories/below-floor")
        param = next(
            (i for i, p in enumerate(paths) if p == "/api/admin/categories/{category_id}"), None
        )
        if param is not None:
            assert below < param, "the literal path must be declared first"


class TestTheControlIsActuallyReachable:
    """A setting an admin cannot set is not a setting.

    `min_price` was added to the schema and written by the controller, and the
    routes take individual form fields rather than that schema -- so the field
    existed everywhere except the one place an admin could reach. The read side
    reported it faithfully and the write side had no way to change it.
    """

    def test_both_category_routes_accept_a_floor(self):
        from fastapi.openapi.utils import get_openapi

        from app.main import app

        spec = get_openapi(title="t", version="1", routes=app.routes)
        for path, method in [
            ("/api/admin/categories", "post"),
            ("/api/admin/categories/{category_id}", "patch"),
        ]:
            operation = spec["paths"][path][method]
            body = operation["requestBody"]["content"]
            fields: list[str] = []
            for media in body.values():
                ref = media.get("schema", {}).get("$ref", "")
                if ref:
                    name = ref.rsplit("/", 1)[-1]
                    fields = list(spec["components"]["schemas"][name].get("properties", {}))
                else:
                    fields = list(media.get("schema", {}).get("properties", {}))
            assert "min_price" in fields, f"{method.upper()} {path} cannot set a floor"

    def test_the_read_side_reports_it_too(self):
        """Otherwise an admin sets a number and the form forgets it on reload."""
        from app.schemas.admin import AdminCategoryRead

        assert "min_price" in AdminCategoryRead.model_fields
