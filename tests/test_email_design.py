"""Every email carries the logo, a way to answer, and nothing a shopper could inject."""

import pytest

from app.core.config import settings
from app.services import email_outbox, email_service
from app.services.email_design import html_to_text, page

NAME = "Ama <b>Serwaa</b>"
CUSTOMER_EMAILS = [
    lambda: email_service.render_email_verification_email(full_name=NAME, code="482913", expires_in_minutes=10),
    lambda: email_service.render_password_reset_email(full_name=NAME, code="482913", expires_in_minutes=10),
    lambda: email_service.render_email_verified_success_email(full_name=NAME),
    lambda: email_service.render_password_changed_success_email(full_name=NAME),
    lambda: email_service.render_vendor_application_pending_email(
        full_name=NAME, store_name="<i>Beads</i>", business_category="Fashion", submitted_at_label="31 Dec 2026"
    ),
    lambda: email_service.render_vendor_application_approved_email(full_name=NAME, store_name="<i>Beads</i>"),
    lambda: email_service.render_vendor_application_rejected_email(
        full_name=NAME, store_name="<i>Beads</i>", reason="<i>Blurred</i>\nTake it again"
    ),
]


@pytest.mark.parametrize("render", CUSTOMER_EMAILS)
def test_a_customer_email_has_the_logo_and_a_way_to_answer(render):
    subject, html, text = render()
    assert subject
    assert "/email/odos.png" in html and 'alt="odos."' in html
    assert "Reply to this email" in html and "Reply to this email" in text
    assert "<i>" not in html
    assert "Hi Ama," in text


@pytest.mark.parametrize("code_email", CUSTOMER_EMAILS[:2])
def test_the_code_is_one_run_of_text_so_it_can_be_copied(code_email):
    _, html, text = code_email()
    assert ">482913</span>" in html and "482913" in text


def test_a_reviewers_line_breaks_are_kept():
    _, html, _ = CUSTOMER_EMAILS[-1]()
    assert "&lt;i&gt;Blurred&lt;/i&gt;<br>Take it again" in html


def test_plain_text_never_carries_the_style_sheet():
    text = html_to_text(page(preview="Preview", body="<p>Words</p>", reason="Why"))
    assert "Words" in text and "{" not in text


def test_a_reply_goes_to_the_mailbox_somebody_reads(monkeypatch):
    sent = {}

    class Accepted:
        status_code = 201

    monkeypatch.setattr(email_outbox, "outbox_is_active", lambda: False)
    monkeypatch.setattr(settings, "brevo_api_key", "test-key")
    monkeypatch.setattr(settings, "brevo_sender_email", "noreply@odos.market")
    monkeypatch.setattr(settings, "support_email", "help@odos.market")
    monkeypatch.setattr(email_service.requests, "post", lambda *a, **k: sent.update(k["json"]) or Accepted())

    email_service.send_transactional_email(
        to_email="ama@example.com", to_name="Ama", subject="Hello", html_content="<p>Hi</p>", text_content="Hi"
    )

    assert sent["sender"]["email"] == "noreply@odos.market"
    assert sent["replyTo"] == {"email": "help@odos.market", "name": "ODOS Support"}
