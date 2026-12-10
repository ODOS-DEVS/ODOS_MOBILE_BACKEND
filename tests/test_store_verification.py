"""The verified badge has to mean a person checked something.

A shop could describe itself however it liked and a shopper had no way to tell
which ones ODOS had actually looked at. These tests pin the one rule that gives
the badge its meaning: it cannot be granted without a certificate on file.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services import store_verification_service as verification


@pytest.fixture(autouse=True)
def _no_cache(monkeypatch):
    """The badge rides on cached payloads; the flush is not what is under test."""
    monkeypatch.setattr(verification, "invalidate_catalog_store", lambda _id: None)
    monkeypatch.setattr(verification, "invalidate_catalog_stores", lambda: None)


def _store(status="unverified", certificate=None):
    return SimpleNamespace(
        id="store-1",
        verification_status=status,
        verified_at=None,
        business_certificate_key=certificate,
    )


def test_a_badge_cannot_be_granted_without_a_certificate():
    """The whole point of the field: evidence, not a claim."""
    with pytest.raises(HTTPException) as caught:
        verification.verify(_store())
    assert caught.value.status_code == 400
    assert "certificate" in caught.value.detail.lower()


def test_an_empty_certificate_key_counts_as_none():
    with pytest.raises(HTTPException):
        verification.verify(_store(certificate="   "))


def test_a_certificate_on_file_lets_the_badge_be_granted():
    store = verification.verify(_store(status="pending", certificate="odos/certs/a/x.pdf"))
    assert store.verification_status == "verified"
    assert store.verified_at is not None


def test_uploading_a_certificate_does_not_verify_you():
    """A vendor who could verify themselves would make the badge worthless."""
    store = verification.submit_certificate(_store(), "odos/certs/a/x.pdf")
    assert store.verification_status == "pending"
    assert store.verified_at is None


def test_uploading_a_certificate_puts_you_in_the_queue():
    store = verification.submit_certificate(_store(), "odos/certs/a/x.pdf")
    assert store.business_certificate_key == "odos/certs/a/x.pdf"
    assert store.verification_status == verification.PENDING


def test_replacing_a_certificate_does_not_cost_a_verified_shop_its_badge():
    """An expiring certificate is renewed while the shop keeps trading."""
    store = _store(status="verified", certificate="odos/certs/a/old.pdf")
    verification.submit_certificate(store, "odos/certs/a/new.pdf")
    assert store.verification_status == "verified", "renewal must not demote a live shop"
    assert store.business_certificate_key == "odos/certs/a/new.pdf"


def test_a_blank_submission_is_refused_rather_than_stored():
    with pytest.raises(HTTPException) as caught:
        verification.submit_certificate(_store(), "   ")
    assert caught.value.status_code == 400


def test_revoking_clears_the_badge_and_its_date():
    store = _store(status="verified", certificate="odos/certs/a/x.pdf")
    store.verified_at = "2026-01-01"
    verification.revoke(store)
    assert store.verification_status == "unverified"
    assert store.verified_at is None


def test_revoking_keeps_the_certificate():
    """It is the record of what was accepted, which matters most when reversed."""
    store = _store(status="verified", certificate="odos/certs/a/x.pdf")
    verification.revoke(store)
    assert store.business_certificate_key == "odos/certs/a/x.pdf"


def test_is_verified_treats_a_missing_status_as_unverified():
    assert verification.is_verified(_store(status=None)) is False
    assert verification.is_verified(_store(status="pending")) is False
    assert verification.is_verified(_store(status="verified")) is True


# -- The limits an unverified shop faces -------------------------------------
#
# A shop can always list products and take orders. Blocking trade would punish
# a shopper for a vendor's paperwork, and the shopper is the one who paid.


def test_an_unverified_shop_cannot_join_a_campaign():
    with pytest.raises(HTTPException) as caught:
        verification.require_verified_for_merchandising(_store())
    assert caught.value.status_code == 403


def test_a_shop_awaiting_review_still_cannot_be_promoted():
    """Pending means we have the document, not that anyone has read it."""
    with pytest.raises(HTTPException):
        verification.require_verified_for_merchandising(
            _store(status="pending", certificate="odos/certs/a/x.pdf")
        )


def test_a_verified_shop_can_be_promoted():
    verification.require_verified_for_merchandising(
        _store(status="verified", certificate="odos/certs/a/x.pdf")
    )


def test_the_merchandising_refusal_says_how_to_fix_it():
    """A 403 that does not name the next step just generates a support ticket."""
    with pytest.raises(HTTPException) as caught:
        verification.require_verified_for_merchandising(_store())
    assert "certificate" in caught.value.detail.lower()


def test_an_unverified_shop_cannot_withdraw():
    with pytest.raises(HTTPException) as caught:
        verification.require_verified_for_withdrawal(_store())
    assert caught.value.status_code == 403


def test_the_withdrawal_refusal_says_the_money_is_safe():
    """Someone told they cannot have their earnings needs to know they are not
    gone. This message is read at the worst possible moment."""
    with pytest.raises(HTTPException) as caught:
        verification.require_verified_for_withdrawal(_store())
    detail = caught.value.detail.lower()
    assert "safe" in detail or "adding up" in detail
    assert "certificate" in detail


def test_a_missing_store_cannot_withdraw():
    """Otherwise the strictest limit is the easiest one to slip past."""
    with pytest.raises(HTTPException) as caught:
        verification.require_verified_for_withdrawal(None)
    assert caught.value.status_code == 403


def test_a_verified_shop_can_withdraw():
    verification.require_verified_for_withdrawal(
        _store(status="verified", certificate="odos/certs/a/x.pdf")
    )


# -- What the API does and does not hand out --------------------------------


def test_no_public_or_vendor_schema_exposes_the_certificate_key():
    """The key is the handle to a document carrying a registered business name
    and number. It is served only by its own admin-gated streaming endpoint."""
    from app.schemas.admin import AdminStoreRead
    from app.schemas.catalog import StoreRead
    from app.schemas.vendor import VendorStoreRead

    for schema in (StoreRead, VendorStoreRead, AdminStoreRead):
        assert "business_certificate_key" not in schema.model_fields, (
            f"{schema.__name__} would leak the certificate's storage key"
        )


def test_the_badge_is_readable_where_it_needs_to_be():
    """A shopper needs the badge, a vendor needs their own state, an admin needs
    a queue. All three read the status; none reads the document."""
    from app.schemas.admin import AdminStoreRead
    from app.schemas.catalog import StoreRead
    from app.schemas.vendor import VendorStoreRead

    for schema in (StoreRead, VendorStoreRead, AdminStoreRead):
        assert "verification_status" in schema.model_fields, schema.__name__


def test_a_vendor_can_tell_whether_they_have_already_uploaded_one():
    """Without this the upload button cannot say 'replace' instead of 'add'."""
    from app.schemas.vendor import VendorStoreRead

    assert "has_business_certificate" in VendorStoreRead.model_fields


def test_a_certificate_may_be_a_pdf_or_a_photograph():
    """A PDF from the Registrar General, or a phone photo of the paper copy --
    both are how this document actually arrives."""
    from app.services.media_service import ALLOWED_DOCUMENT_CONTENT_TYPES

    assert "application/pdf" in ALLOWED_DOCUMENT_CONTENT_TYPES
    assert "image/jpeg" in ALLOWED_DOCUMENT_CONTENT_TYPES
    assert "image/png" in ALLOWED_DOCUMENT_CONTENT_TYPES


def test_nothing_executable_is_accepted():
    from app.services.media_service import ALLOWED_DOCUMENT_CONTENT_TYPES

    for banned in (
        "application/x-msdownload",
        "application/octet-stream",
        "text/html",
        "image/svg+xml",
    ):
        assert banned not in ALLOWED_DOCUMENT_CONTENT_TYPES, banned


def test_a_stored_certificate_reference_is_never_a_url():
    """Storing a URL is the mistake this whole path exists to avoid."""
    import inspect

    from app.services.media_service import fetch_private_document

    source = inspect.getsource(fetch_private_document)
    assert "s3:" in source and "cloudinary:" in source, (
        "keys are namespaced by backend, not stored as addresses"
    )


# -- The certificate supplied at application time ---------------------------


def test_the_application_says_whether_a_certificate_is_on_file():
    """A reviewer needs to know there is something to open before opening it."""
    from app.schemas.vendor import VendorApplicationRead

    assert "has_business_certificate" in VendorApplicationRead.model_fields


def test_the_applications_certificate_key_is_never_served():
    from app.schemas.vendor import VendorApplicationListItem, VendorApplicationRead

    for schema in (VendorApplicationRead, VendorApplicationListItem):
        assert "business_certificate_key" not in schema.model_fields, schema.__name__


def test_the_model_reports_on_file_without_handing_over_the_key():
    from app.models.vendor import VendorApplication

    application = VendorApplication()
    assert application.has_business_certificate is False

    application.business_certificate_key = "   "
    assert application.has_business_certificate is False, "whitespace is not a document"

    application.business_certificate_key = "cloudinary:odos/certs/x"
    assert application.has_business_certificate is True


def test_approval_queues_the_certificate_rather_than_granting_the_badge():
    """Approving someone to trade and accepting their paperwork are two
    decisions. Only the second earns the badge."""
    from types import SimpleNamespace

    store = SimpleNamespace(
        id="store-1",
        verification_status="unverified",
        verified_at=None,
        business_certificate_key=None,
    )
    verification.submit_certificate(store, "cloudinary:odos/certs/x")
    assert store.verification_status == "pending"
    assert store.verified_at is None
