"""Staging keeps email in an outbox so testers can read their codes; production never does."""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.services import email_outbox, email_service


class _Borrowed:
    """Hands the test's rolled-back session to code that opens its own."""

    def __init__(self, session):
        self.session = session

    def __enter__(self):
        return self.session

    def __exit__(self, *_exc):
        return False


@pytest.fixture
def outbox_db(db, monkeypatch):
    monkeypatch.setattr(email_outbox, "SessionLocal", lambda: _Borrowed(db))
    return db


def _send(to="tester@staging.example"):
    email_service.send_transactional_email(
        to_email=to, to_name="Tester", subject="Your ODOS code",
        html_content="<p>Your code is 482913</p>", text_content="Your code is 482913.",
    )


def test_staging_stores_the_email_and_its_code_instead_of_calling_brevo(monkeypatch, outbox_db):
    monkeypatch.setattr(settings, "coolify_branch", "staging")
    monkeypatch.setattr(email_service.requests, "post", lambda *a, **k: pytest.fail("called Brevo"))

    _send()

    [mail] = email_outbox.list_emails(to="tester@staging")
    assert mail["subject"] == "Your ODOS code"
    assert mail["code"] == "482913"
    assert email_outbox.list_emails(to="nobody-matches-this") == []


def test_production_never_uses_the_outbox_even_if_asked(monkeypatch):
    monkeypatch.setattr(settings, "coolify_branch", "main")
    monkeypatch.setattr(settings, "sentry_environment", "production")
    monkeypatch.setattr(settings, "email_outbox_enabled", True)

    assert email_outbox.outbox_is_active() is False


def test_the_outbox_keeps_only_the_latest(monkeypatch, outbox_db):
    monkeypatch.setattr(email_outbox, "OUTBOX_LIMIT", 3)
    for n in range(5):
        email_outbox.store_email(to_email=f"keep-{n}@x", to_name=None, subject=str(n),
                                 text_content="", html_content="")
    assert len(email_outbox.list_emails(to="keep-")) <= 3


def test_staging_keeps_phone_codes_and_texts_instead_of_sending_them(monkeypatch, outbox_db):
    from app.services import arkesel_service, sms_service

    monkeypatch.setattr(settings, "coolify_branch", "staging")
    monkeypatch.setattr(settings, "arkesel_api_key", "configured")
    monkeypatch.setattr(settings, "arkesel_sender_id", "ODOS")
    monkeypatch.setattr(arkesel_service.httpx, "post", lambda *a, **k: pytest.fail("sent a real text"))

    # Arkesel looks configured, but staging must not use it: codes are local.
    assert settings.arkesel_is_configured is False

    sms_service.send_phone_verification_code(phone_number="0200000999", code="551177")
    arkesel_service.send_sms(phone_number="0200000999", message="Order ORD-1 is on its way")

    mails = email_outbox.list_emails(to="0200000999")
    assert {m["code"] for m in mails} >= {"551177"}
    assert any("on its way" in m["text"] for m in mails)
