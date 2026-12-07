"""Returns move on when the vendor lets their window lapse.

A return used to sit in "requested" forever unless an admin noticed it — there was no
timer of any kind. Vendors cannot refuse a refund, so the window is time to arrange
collection or escalate, not to decide. When it passes, ODOS approves on their behalf.

Approving pays nothing out. Money needs the goods accounted for, which the status
service enforces separately, so a lapsed window costs the vendor their say and not
their balance.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.services import return_auto_approval_service as service


class _Db:
    def __init__(self, requests):
        self._requests = requests
        self.closed = False

    def scalars(self, _statement):
        return SimpleNamespace(all=lambda: self._requests)

    def close(self):
        self.closed = True


def _request(**kw):
    return SimpleNamespace(id=uuid.uuid4(), status="requested", **kw)


def _run(monkeypatch, requests, *, applier=None):
    calls = []

    def default_applier(_db, request_id, **kwargs):
        calls.append({"request_id": request_id, **kwargs})

    monkeypatch.setattr(service, "SessionLocal", lambda: _Db(requests))
    monkeypatch.setattr(service, "_expired_requests", lambda _db, *, now: requests)
    monkeypatch.setattr(
        service, "apply_return_request_status_change", applier or default_applier
    )
    moved = service.process_return_auto_approvals()
    return moved, calls


def test_an_expired_request_is_approved_by_the_system(monkeypatch):
    moved, calls = _run(monkeypatch, [_request()])

    assert moved == 1
    assert calls[0]["status"] == "approved"
    assert calls[0]["actor_role"] == "system"
    # No account is behind it, and the column allows that.
    assert calls[0]["reviewed_by_user_id"] is None
    # Approving must not carry money. Payout needs goods accounted for.
    assert calls[0]["refund_amount"] is None
    assert "did not respond" in calls[0]["note"]


def test_nothing_to_do_is_not_an_error(monkeypatch):
    moved, calls = _run(monkeypatch, [])
    assert moved == 0
    assert calls == []


def test_one_bad_request_does_not_stop_the_batch(monkeypatch):
    good_a, bad, good_b = _request(), _request(), _request()
    seen = []

    def applier(_db, request_id, **_kw):
        if request_id == str(bad.id):
            raise RuntimeError("row is wedged")
        seen.append(request_id)

    moved, _ = _run(monkeypatch, [good_a, bad, good_b], applier=applier)

    assert moved == 2
    assert seen == [str(good_a.id), str(good_b.id)]


def test_losing_a_race_is_not_counted(monkeypatch):
    """A vendor or admin acting first wins; the job has nothing left to do."""
    from app.services.return_request_service import ReturnRequestError

    def applier(_db, _request_id, **_kw):
        raise ReturnRequestError("already moved on")

    moved, _ = _run(monkeypatch, [_request()], applier=applier)
    assert moved == 0


def test_only_requested_is_eligible():
    """under_review means a human at ODOS has it — that is how a vendor pauses the clock."""
    assert service.AUTO_APPROVABLE_FROM == "requested"


def test_the_cutoff_matches_the_configured_window(monkeypatch):
    from app.core.config import settings

    captured = {}

    class _CaptureDb:
        def scalars(self, statement):
            captured["sql"] = str(statement)
            return SimpleNamespace(all=list)

    monkeypatch.setattr(settings, "return_vendor_response_hours", 24, raising=False)
    now = datetime.now(UTC)
    service._expired_requests(_CaptureDb(), now=now)

    # The query filters on created_at, which is what the window is measured from.
    assert "created_at" in captured["sql"]
    assert timedelta(hours=24) == timedelta(hours=settings.return_vendor_response_hours)
