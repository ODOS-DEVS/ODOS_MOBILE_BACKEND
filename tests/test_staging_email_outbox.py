"""Staging keeps email in an outbox so testers can read their codes; production never does."""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.services import email_outbox, email_service


class _FakeRedis:
    def __init__(self):
        self.items: list[str] = []

    def pipeline(self):
        return self

    def lpush(self, _key, value):
        self.items.insert(0, value)

    def ltrim(self, _key, start, end):
        self.items = self.items[start : end + 1]

    def expire(self, *_a):
        pass

    def execute(self):
        pass

    def lrange(self, _key, start, end):
        return self.items[start : end + 1]


@pytest.fixture
def fake_redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(email_outbox, "get_redis", lambda: fake)
    return fake


def _send():
    email_service.send_transactional_email(
        to_email="tester@staging.example", to_name="Tester", subject="Your ODOS code",
        html_content="<p>Your code is 482913</p>", text_content="Your code is 482913.",
    )


def test_staging_stores_the_email_and_its_code_instead_of_calling_brevo(monkeypatch, fake_redis):
    monkeypatch.setattr(settings, "coolify_branch", "staging")
    monkeypatch.setattr(email_service.requests, "post", lambda *a, **k: pytest.fail("called Brevo"))

    _send()

    [mail] = email_outbox.list_emails(to="tester@staging")
    assert mail["subject"] == "Your ODOS code"
    assert mail["code"] == "482913"
    assert email_outbox.list_emails(to="someone-else") == []


def test_production_never_uses_the_outbox_even_if_asked(monkeypatch, fake_redis):
    monkeypatch.setattr(settings, "coolify_branch", "main")
    monkeypatch.setattr(settings, "sentry_environment", "production")
    monkeypatch.setattr(settings, "email_outbox_enabled", True)

    assert email_outbox.outbox_is_active() is False


def test_the_outbox_keeps_only_the_latest(monkeypatch, fake_redis):
    monkeypatch.setattr(email_outbox, "OUTBOX_LIMIT", 3)
    for n in range(5):
        email_outbox.store_email(to_email=f"t{n}@x", to_name=None, subject=str(n), text_content="", html_content="")
    assert [m["subject"] for m in email_outbox.list_emails()] == ["4", "3", "2"]
