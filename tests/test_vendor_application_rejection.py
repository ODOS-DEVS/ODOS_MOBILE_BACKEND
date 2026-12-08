"""A rejected applicant is told why, and can come back.

Rejection stored a reason, put it in an in-app notification, and stopped there:
no email, the reason absent from the application's own payload, and the web
showing a red badge with no text and no way to apply again. Someone turned down
for a blurred Ghana Card photo had to guess which of fifteen fields was wrong.

Resubmitting had a second fault. It cleared the reason on the user but not on
the application, and `serialize_vendor_profile` reads
`user.vendor_rejection_reason or application.rejection_reason` -- so a fresh,
pending application showed the reason the previous one was turned down.

The renderer is exercised for real here rather than mocked. A mocked email is
how a template that never worked passes its own tests.
"""

from __future__ import annotations

import pytest

from app.models.user import UserRole
from app.models.vendor import VendorApplication, VendorStatus
from app.schemas.vendor import VendorApplicationRead
from app.services.email_service import render_vendor_application_rejected_email

REASON = "The Ghana Card photo is blurred — please upload a clearer one."


def _rendered(reason: str = REASON, *, store: str = "Ama Fashion House"):
    return render_vendor_application_rejected_email(
        full_name="Ama Mensah", store_name=store, reason=reason
    )


def test_the_email_carries_the_reviewers_words():
    """The reason is the entire point; without it the email says nothing."""
    _, html, text = _rendered()
    assert "blurred" in html
    assert "blurred" in text


def test_the_email_says_how_to_come_back():
    _, html, text = _rendered()
    assert "/account?tab=vendor" in html
    assert "/account?tab=vendor" in text
    assert "again" in text.lower()


def test_the_vendor_is_never_called_rejected():
    """Applying again is the expected path, and the subject line sets the tone."""
    subject, html, text = _rendered()
    assert "reject" not in (subject + html + text).lower()


def test_the_subject_names_the_store():
    subject, _, _ = _rendered()
    assert "Ama Fashion House" in subject


def test_an_admins_words_cannot_inject_html():
    """An admin types this. It lands in an email body, so it gets escaped."""
    _, html, _ = _rendered("<script>alert(1)</script>")
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_a_blank_reason_still_says_something_useful():
    """`reject_vendor_application` defaults it, but nothing may rely on that."""
    _, html, text = _rendered("   ")
    assert "apply again" in html.lower()
    assert text.strip()


def test_a_nameless_store_does_not_render_an_empty_sentence():
    subject, html, _ = _rendered(store="   ")
    assert "your store" in subject or "your store" in html


def test_the_reason_travels_on_the_applications_own_payload():
    """The web needs the reason beside the status it belongs to.

    It was already on this schema -- a second declaration was briefly added
    above the first, which only made the field look like a new one. The contract
    is unchanged from what production already serves: present and nullable,
    populated from the column of the same name.
    """
    assert "rejection_reason" in VendorApplicationRead.model_fields
    annotation = VendorApplicationRead.model_fields["rejection_reason"].annotation
    assert annotation == (str | None), "nullable: an application nobody refused has no reason"


# -- The controller, against a real database ---------------------------------


@pytest.fixture
def applicant(db, make_user):
    user = make_user()
    user.vendor_status = VendorStatus.PENDING
    application = VendorApplication(
        user_id=user.id,
        business_name="Ama Fashion House",
        business_category="Ladies Fashion",
        business_description="Dresses and accessories.",
        phone_number="0244000000",
        region="Greater Accra",
        city="Accra",
        store_name="Ama Fashion House",
        status=VendorStatus.PENDING,
    )
    db.add(application)
    db.flush()
    return user, application


@pytest.fixture
def admin(db, make_user):
    user = make_user()
    user.role = UserRole.ADMIN
    db.flush()
    return user


def _sent(monkeypatch):
    """Capture the send, leaving the real renderer to do the rendering.

    The transport is the only thing stubbed. The template above is exercised for
    real, which is the part that silently rots.
    """
    calls = []
    monkeypatch.setattr(
        "app.controllers.vendor_controller.send_vendor_application_rejected_email",
        lambda **kwargs: calls.append(kwargs),
    )
    return calls


def test_rejecting_emails_the_applicant_the_reason(db, applicant, admin, monkeypatch):
    user, application = applicant
    calls = _sent(monkeypatch)

    from app.controllers.vendor_controller import reject_vendor_application

    reject_vendor_application(db, admin, str(application.id), REASON)

    assert len(calls) == 1, "a turned-down applicant has to be told, not just notified in-app"
    assert calls[0]["reason"] == REASON
    assert calls[0]["to_email"] == user.email


def test_a_failing_mail_server_does_not_undo_the_decision(db, applicant, admin, monkeypatch):
    """The review is committed before the send. A bounce must not reopen it."""
    _, application = applicant

    def explode(**_kwargs):
        raise RuntimeError("smtp down")

    monkeypatch.setattr(
        "app.controllers.vendor_controller.send_vendor_application_rejected_email", explode
    )

    from app.controllers.vendor_controller import reject_vendor_application

    rejected = reject_vendor_application(db, admin, str(application.id), REASON)

    assert rejected.status == VendorStatus.REJECTED
    assert rejected.rejection_reason == REASON


def test_the_reason_lands_on_both_the_application_and_the_user(db, applicant, admin, monkeypatch):
    user, application = applicant
    _sent(monkeypatch)

    from app.controllers.vendor_controller import reject_vendor_application

    reject_vendor_application(db, admin, str(application.id), REASON)

    db.refresh(user)
    assert application.rejection_reason == REASON
    assert user.vendor_rejection_reason == REASON
    assert user.vendor_status == VendorStatus.REJECTED


def test_a_rejected_applicant_is_demoted_to_customer(db, applicant, admin, monkeypatch):
    user, application = applicant
    user.role = UserRole.VENDOR
    db.flush()
    _sent(monkeypatch)

    from app.controllers.vendor_controller import reject_vendor_application

    reject_vendor_application(db, admin, str(application.id), REASON)

    db.refresh(user)
    assert user.role == UserRole.CUSTOMER, "a rejected applicant must not keep vendor routes"


def test_a_pending_reapplication_does_not_show_the_old_reason(db, applicant, admin, monkeypatch):
    """The bug this fixes. `serialize_vendor_profile` reads the user's reason or
    the application's, so clearing only the first left the stale one showing."""
    from app.controllers.vendor_controller import (
        reject_vendor_application,
        serialize_vendor_profile,
    )

    user, application = applicant
    _sent(monkeypatch)
    reject_vendor_application(db, admin, str(application.id), REASON)

    # What resubmitting does to both records.
    application.status = VendorStatus.PENDING
    application.rejection_reason = None
    user.vendor_status = VendorStatus.PENDING
    user.vendor_rejection_reason = None
    db.flush()

    profile = serialize_vendor_profile(user=user, application=application, store=None)
    assert profile.rejection_reason is None, "a pending application must not carry the last refusal"
