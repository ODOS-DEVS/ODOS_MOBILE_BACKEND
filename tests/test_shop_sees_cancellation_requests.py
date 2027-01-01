"""A shopper asking to cancel must not make the order vanish from the shop.

The shop is the one who answers. Its order list left out every order it may not
pack, this one included, so the request could only be found by its notification,
and that opened the shopper's order page.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from test_vendor_sees_orders_cancelled_after_payment import _approve
from test_wallet_paid_cancellations_refund_to_wallet import _paid_order

from app.models import NotificationEvent


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    import app.controllers.order_controller as order_controller

    monkeypatch.setattr(order_controller, "_broadcast_order_realtime", lambda *_a, **_k: None)


def _asked(db, make_user):
    order, shopper, vendor = _paid_order(db, make_user, paid_with="momo")
    order.cancellation_status = "requested"
    _approve(db, vendor)
    return order, shopper, vendor


def test_the_order_stays_on_the_shops_list(db, make_user):
    from app.controllers.vendor_controller import list_vendor_orders

    order, _shopper, vendor = _asked(db, make_user)
    listed = {o.id: o for o in list_vendor_orders(db, vendor)}
    assert listed[order.id].cancellation_status == "requested"


def test_the_shop_still_cannot_pack_it(db, make_user):
    from app.services.order_fulfilment_service import fulfilment_block_reason

    order, _shopper, _vendor = _asked(db, make_user)
    assert "asked to cancel" in fulfilment_block_reason(order)


def test_the_shop_is_not_chased_to_pack_it(db, make_user):
    from app.controllers.vendor_controller import list_vendor_orders_payloads
    from app.services.vendor_order_reminder_service import _waits_on_the_shop

    order, _shopper, vendor = _asked(db, make_user)
    payload = next(o for o in list_vendor_orders_payloads(db, vendor) if o.id == order.id)
    assert not _waits_on_the_shop(payload)


def test_each_side_is_sent_to_its_own_order_page(db, make_user):
    from app.controllers.order_cancellation_controller import _notify

    order, shopper, vendor = _asked(db, make_user)
    for person, to_shop in ((vendor, True), (shopper, False)):
        _notify(db, person.id, order=order, kind="order_cancellation_requested", title="t", body="b", to_shop=to_shop)
    db.commit()
    routes = {
        person: db.scalar(
            select(NotificationEvent.route_type).where(
                NotificationEvent.user_id == person,
                NotificationEvent.kind == "order_cancellation_requested",
            )
        )
        for person in (vendor.id, shopper.id)
    }
    assert routes == {vendor.id: "vendor_order", shopper.id: "order"}


@pytest.mark.parametrize("price", [420.50, 0.55, 33.33, 1249.95])
def test_a_shops_figures_add_up(db, make_user, price):
    from app.services.finance_math import vendor_allocation_map

    order, _shopper, vendor = _paid_order(db, make_user, paid_with="momo")
    order.discount_amount = 0
    order.items[0].line_total = order.items[0].unit_price = order.subtotal_amount = price
    a = vendor_allocation_map(order, commission_rate=0.01)[vendor.id]
    assert round(a["gross_amount"] - a["commission_amount"], 2) == a["net_amount"]
