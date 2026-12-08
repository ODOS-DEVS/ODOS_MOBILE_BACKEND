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
