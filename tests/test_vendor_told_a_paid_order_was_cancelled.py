"""A vendor cannot refund, and is told who is.

Only paid orders reach a vendor, so one disappearing from their list is
otherwise unexplained. And a vendor who sees the word "refund" without context
reasonably assumes it is coming out of their money.

It is not. A vendor is settled when a package is delivered — settlement becomes
eligible at that moment and not before — so a cancelled order never reached
them, ODOS is still holding the payment, and ODOS gives it back.

These assert the two things that enforce that: the vendor has no route to settle
a refund, and nothing waits on a vendor action that cannot happen.
"""

from __future__ import annotations

import inspect

from app.main import app


def test_a_vendor_has_no_way_to_settle_a_refund():
    """Read-only. They have none of ODOS's money to give back."""
    routes = {
        (tuple(sorted(r.methods)), r.path)
        for r in app.routes
        if "vendor/refunds" in getattr(r, "path", "")
    }
    assert routes == {(("GET",), "/api/vendor/refunds")}, routes


def test_refunds_are_not_held_behind_a_vendor_window():
    """The window assumed a vendor would act. None can, so a shopper waits for nothing."""
    from app.services import refund_escalation_service as svc

    source = inspect.getsource(svc)
    assert "return_vendor_response_hours" not in source
    assert "_outstanding" in source


def test_the_cancellation_notice_tells_the_vendor_they_owe_nothing(monkeypatch):
    """Exercised through the real controller, not by rebuilding its string."""
    from types import SimpleNamespace

    from app.controllers import order_cancellation_controller as ctrl

    sent: list[dict] = []
    monkeypatch.setattr(ctrl, "_notify", lambda _db, uid, **kw: sent.append({"to": uid, **kw}))
    monkeypatch.setattr(ctrl, "_restore_inventory", lambda *_a, **_k: None)
    monkeypatch.setattr(ctrl, "record_order_status_event", lambda *_a, **_k: None)
    monkeypatch.setattr(ctrl, "_order_vendor_ids", lambda _db, _order: ["vendor-1"])
    monkeypatch.setattr(ctrl.st, "refund_is_owed", lambda _order: True)
    monkeypatch.setattr(
        ctrl, "_open_refund", lambda *_a, **_k: SimpleNamespace(amount=180.0, reference="RFD-1")
    )

    order = SimpleNamespace(
        id="order-1", order_number="ORD-2001", user_id="buyer-1",
        status=None, cancellation_status=None, cancelled_at=None, progress=1,
        tracking_eta="x", cancellation_decided_at=None, cancellation_decided_by=None,
        cancellation_reason="Changed my mind", refund_status=None,
    )

    class _Db:
        def commit(self): pass
        def refresh(self, _o): pass

    ctrl._finalise_cancellation(_Db(), order, decided_by=SimpleNamespace(id="admin-1"),
                                actor_role="admin")

    vendor_notices = [n for n in sent if n["to"] == "vendor-1"]
    assert vendor_notices, "the vendor was not told at all"
    body = vendor_notices[0]["body"]
    assert "ODOS is refunding" in body
    assert "nothing is owed by you" in body
