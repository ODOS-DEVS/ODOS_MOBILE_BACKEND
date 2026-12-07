"""The vendor must learn that a refund was raised against their item.

Before this, opening a return notified the shopper and alerted an admin. The vendor —
who packed the item, and out of whose wallet the money comes — was told nothing. They
found out when their balance moved.

They cannot refuse a refund, so the alert is not asking for a decision. It is so they
can arrange collection, contact the shopper, or raise a problem before money moves.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

from app.controllers import order_controller


def _args(**overrides):
    order = SimpleNamespace(id=uuid.uuid4(), order_number="ORD-1001")
    item = SimpleNamespace(
        vendor_user_id=uuid.uuid4(),
        title="Vitamin C Lotion",
        unit_price=150.0,
        image_key="products/lotion.png",
    )
    request = SimpleNamespace(
        id=uuid.uuid4(), request_type="refund", refund_amount=150.0, quantity=1
    )
    return {"order": order, "order_item": item, "return_request": request, **overrides}


class _Db:
    def __init__(self, user=None):
        self._user = user
        self.committed = False
        self.rolled_back = False

    def get(self, _model, _id):
        return self._user

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def _capture(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        order_controller,
        "create_notification_event",
        lambda _db, user, **kw: seen.update(user=user, **kw) or SimpleNamespace(id="evt"),
    )
    monkeypatch.setattr(order_controller, "send_vendor_order_push", lambda **kw: seen.update(push=kw))
    monkeypatch.setattr(order_controller, "build_push_data", lambda **kw: kw)
    return seen


def test_the_vendor_is_notified_and_sent_to_the_order(monkeypatch):
    vendor = SimpleNamespace(id=uuid.uuid4())
    seen = _capture(monkeypatch)
    args = _args()

    order_controller._notify_vendor_of_return_request(_Db(vendor), **args)

    assert seen["user"] is vendor
    assert seen["kind"] == "vendor_return_requested"
    assert seen["title"] == "Refund requested"
    # Routed at the order, which the vendor order page can now open whatever state it is in.
    assert seen["route_type"] == "vendor_order"
    assert seen["route_target_id"] == str(args["order"].id)
    # The amount is the point: it is coming out of their wallet.
    assert "150.00" in seen["body"]
    assert args["order"].order_number in seen["body"]


def test_a_return_without_money_does_not_claim_an_amount(monkeypatch):
    seen = _capture(monkeypatch)
    args = _args(return_request=SimpleNamespace(
        id=uuid.uuid4(), request_type="return", refund_amount=None, quantity=1
    ))

    order_controller._notify_vendor_of_return_request(_Db(SimpleNamespace(id=uuid.uuid4())), **args)

    assert seen["title"] == "Return requested"
    assert "GHS" not in seen["body"]


def test_an_item_with_no_vendor_is_skipped_quietly(monkeypatch):
    seen = _capture(monkeypatch)
    args = _args()
    args["order_item"].vendor_user_id = None

    order_controller._notify_vendor_of_return_request(_Db(None), **args)

    assert seen == {}


def test_a_failed_alert_does_not_undo_the_return(monkeypatch):
    """The shopper's return already succeeded. A broken push must not roll it back."""
    def explode(*_a, **_k):
        raise RuntimeError("push gateway down")

    monkeypatch.setattr(order_controller, "create_notification_event", explode)
    db = _Db(SimpleNamespace(id=uuid.uuid4()))

    order_controller._notify_vendor_of_return_request(db, **_args())  # must not raise

    assert db.rolled_back is True
    assert db.committed is False
