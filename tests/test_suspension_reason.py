"""A suspended vendor can be told why.

Suspending closed the vendor's stores and changed their status and recorded
nothing about why, so no copy change could explain it -- there was nothing to
show. The column exists so a reason can be given, never so one must be: a fraud
suspension has to be instant.
"""

from __future__ import annotations

import pydantic
import pytest

from app.schemas.admin import AdminVendorStatusUpdate


class TestTheAdminForm:
    def test_a_reason_is_optional(self):
        """Nothing may stand between an admin and stopping active harm."""
        assert AdminVendorStatusUpdate(status="suspended").reason is None

    def test_a_reason_is_kept_when_given(self):
        row = AdminVendorStatusUpdate(status="suspended", reason="Counterfeit goods reported twice.")
        assert row.reason == "Counterfeit goods reported twice."

    @pytest.mark.parametrize("blank", ["", "   ", "\n\t "])
    def test_a_blank_box_is_no_reason_rather_than_an_empty_note(self, blank):
        assert AdminVendorStatusUpdate(status="suspended", reason=blank).reason is None

    def test_a_reason_cannot_outgrow_its_column(self):
        with pytest.raises(pydantic.ValidationError):
            AdminVendorStatusUpdate(status="suspended", reason="x" * 501)

    def test_the_status_still_normalises(self):
        assert AdminVendorStatusUpdate(status="  SUSPENDED  ").status == "suspended"


class TestWhatTheVendorSees:
    def test_the_field_reaches_the_vendors_own_profile(self):
        """Exposed on the user schema, or the vendor can never read it."""
        from app.schemas.user import UserRead

        assert "vendor_suspension_reason" in UserRead.model_fields

    def test_it_defaults_to_none_rather_than_a_string(self):
        """Null means "no reason recorded", which the copy must not dress up
        as an explanation that exists."""
        from app.schemas.user import UserRead

        assert UserRead.model_fields["vendor_suspension_reason"].default is None

    def test_it_is_separate_from_the_rejection_reason(self):
        """Reusing that column would have the note vanish when an unrelated
        application was resubmitted."""
        from app.models.user import User

        assert hasattr(User, "vendor_suspension_reason")
        assert hasattr(User, "vendor_rejection_reason")
