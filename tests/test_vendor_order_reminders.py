"""A shop hears about a waiting order once per step, never backwards.

An order already hours old when the reminders first saw it got the 45 minute
one, then the 30, the 15 and the 5 over the next minutes, each saying it had
been waiting that long. Four lines for one order buried everything else.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from test_vendor_sees_orders_cancelled_after_payment import _approve
from test_wallet_paid_cancellations_refund_to_wallet import _paid_order

import app.services.vendor_order_reminder_service as reminders
from app.models import NotificationEvent


@pytest.fixture
def tick(db, make_user, monkeypatch):
    order, _shopper, vendor = _paid_order(db, make_user, paid_with="momo")
    _approve(db, vendor)
    pushed: list[str] = []
    monkeypatch.setattr(reminders, "SessionLocal", lambda: db)
    monkeypatch.setattr(db, "close", lambda: None)
    monkeypatch.setattr(reminders, "send_vendor_order_push", lambda **push: pushed.append(push["title"]))

    def _tick(age_minutes: int) -> list[NotificationEvent]:
        order.paid_at = datetime.now(UTC) - timedelta(minutes=age_minutes, seconds=5)
        db.commit()
        reminders.process_vendor_order_reminders()
        return list(
            db.scalars(
                select(NotificationEvent).where(
                    NotificationEvent.user_id == vendor.id,
                    NotificationEvent.kind.startswith("vendor_order_reminder_"),
                )
            )
        )

    _tick.pushed = pushed
    _tick.order = order
    return _tick


def test_an_old_order_is_reminded_once_and_never_counts_down(tick):
    for _ in range(4):
        rows = tick(12 * 60)
    assert [row.kind for row in rows] == ["vendor_order_reminder_45"]
    assert len(tick.pushed) == 1
    assert "12 hours" in rows[0].body


def test_each_step_replaces_the_one_before_it(tick):
    assert tick(2) == []
    assert [row.kind for row in tick(6)] == ["vendor_order_reminder_5"]
    assert [row.kind for row in tick(8)] == ["vendor_order_reminder_5"]
    rows = tick(16)
    assert [row.kind for row in rows] == ["vendor_order_reminder_15"]
    assert rows[0].title == f"Order {tick.order.order_number} is waiting"
    assert "15 minutes" in rows[0].body
    assert tick(31)[0].title == f"Order {tick.order.order_number} is running late"
    assert len(tick.pushed) == 3
