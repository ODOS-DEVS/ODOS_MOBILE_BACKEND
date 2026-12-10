"""ODOS refunds a cancelled paid order.

A vendor is settled only when a package is delivered, so a cancelled paid order
never reached them — the money is still ODOS's and ODOS gives it back. There is
no vendor step and no window, because there is no action a vendor could take.

There was a window briefly. It assumed the vendor would settle the refund and
gave them a day to do it, which made a shopper wait on something nobody could do.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from fastapi import HTTPException

from app.services import refund_escalation_service as service


class _Db:
    def __init__(self, actor=None):
        self._actor = actor
        self.closed = False

    def scalar(self, _statement):
        return self._actor

    def close(self):
        self.closed = True


def _refund():
    return SimpleNamespace(id=uuid.uuid4(), status="pending")


def _run(monkeypatch, refunds, *, settler=None, actor=SimpleNamespace(id=uuid.uuid4())):
    calls = []

    def default(_db, _actor, refund_id, **kwargs):
        calls.append({"refund_id": refund_id, **kwargs})

    monkeypatch.setattr(service, "SessionLocal", lambda: _Db(actor))
    monkeypatch.setattr(service, "_outstanding", lambda _db, *, now: refunds)
    monkeypatch.setattr(
        "app.controllers.order_cancellation_controller.settle_refund_to_wallet",
        settler or default,
    )
    return service.process_refund_escalations(), calls


def test_an_outstanding_refund_is_paid_by_odos(monkeypatch):
    refund = _refund()
    settled, calls = _run(monkeypatch, [refund])

    assert settled == 1
    assert calls[0]["refund_id"] == refund.id
    # Recorded as the system acting, not as a vendor who did nothing.
    assert calls[0]["actor_role"] == "system"


def test_nothing_outstanding_is_not_an_error(monkeypatch):
    settled, calls = _run(monkeypatch, [])
    assert settled == 0
    assert calls == []


def test_a_refund_someone_settled_first_is_skipped(monkeypatch):
    """409 from the settle path: it is already paid. Not this job's problem."""
    def conflict(*_a, **_k):
        raise HTTPException(status_code=409, detail="already paid out")

    settled, _ = _run(monkeypatch, [_refund()], settler=conflict)
    assert settled == 0


def test_a_refund_that_cannot_go_to_a_wallet_is_left_for_a_person(monkeypatch):
    def unprocessable(*_a, **_k):
        raise HTTPException(status_code=422, detail="settle as a transfer instead")

    settled, _ = _run(monkeypatch, [_refund()], settler=unprocessable)
    assert settled == 0


def test_one_failure_does_not_strand_the_batch(monkeypatch):
    good_a, bad, good_b = _refund(), _refund(), _refund()
    seen = []

    def settler(_db, _actor, refund_id, **_kw):
        if refund_id == bad.id:
            raise RuntimeError("row is wedged")
        seen.append(refund_id)

    settled, _ = _run(monkeypatch, [good_a, bad, good_b], settler=settler)
    assert settled == 2
    assert seen == [good_a.id, good_b.id]


def test_nothing_moves_without_an_actor_to_record(monkeypatch):
    """Money moving with nobody recorded against it is worse than a late refund."""
    settled, calls = _run(monkeypatch, [_refund()], actor=None)
    assert settled == 0
    assert calls == []


def test_only_pending_refunds_are_eligible():
    """"processing" means a transfer is already in flight. Paying again would double it."""
    assert service.ESCALATABLE_FROM == "pending"
