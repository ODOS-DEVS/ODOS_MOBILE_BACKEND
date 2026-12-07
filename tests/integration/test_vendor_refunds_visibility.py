"""A vendor sees refunds against their orders, and only theirs.

A cancelled paid order creates an OrderRefund; a returned item creates a
ReturnRequest. Only the second had a vendor-facing view, so a vendor whose
customer cancelled saw nothing at all — the money left their settlement and the
balance was the first they knew.

Two shapes have to appear. A refund raised against this vendor's part of a
multi-vendor order, and a whole-order refund on an order containing their items:
the second has no vendor_user_id at all, so filtering on that column alone would
hide exactly the case a single-vendor shop sees most.

And one must not: another vendor's refund. An id in a URL is a guess until proven.
"""

from __future__ import annotations

import uuid

from tests.conftest import requires_db

pytestmark = requires_db


def _vendor(db, make_user):
    """An approved vendor. require_vendor_access refuses anything less, which is
    correct — a pending application has no business reading refund records."""
    from app.models.user import VendorStatus

    user = make_user(role="vendor")
    user.vendor_status = VendorStatus.APPROVED
    db.flush()
    return user


def _order_with_item(db, *, buyer, vendor):
    from app.models import Order, OrderItem

    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}",
        user_id=buyer.id,
        subtotal_amount=150.0,
        total_amount=180.0,
        payment_status="paid",
        payment_type="momo",
        payment_label="Test payment method",
        address_full_name="Test Recipient",
        address_phone="+233500000000",
        address_street="Test Street",
        address_city="Accra",
        address_region="Greater Accra",
    )
    db.add(order)
    db.flush()
    item = OrderItem(
        order_id=order.id,
        product_id=f"prod-{uuid.uuid4().hex[:8]}",
        vendor_user_id=vendor.id,
        title="Vitamin C Lotion",
        unit_price=150.0,
        line_total=150.0,
        quantity=1,
        image_key="products/lotion.png",
    )
    db.add(item)
    db.flush()
    return order


def _refund(db, order, *, vendor_user_id=None, amount=180.0, status="pending"):
    from app.models import OrderRefund

    refund = OrderRefund(
        reference=f"RFD-{uuid.uuid4().hex[:8].upper()}",
        order_id=order.id,
        vendor_user_id=vendor_user_id,
        amount=amount,
        status=status,
    )
    db.add(refund)
    db.flush()
    return refund


def test_a_whole_order_refund_shows_for_the_vendor_on_that_order(db, make_user):
    """vendor_user_id is null here. Filtering on it alone would hide this."""
    from app.controllers.vendor.refunds import list_vendor_refunds

    vendor, buyer = _vendor(db, make_user), make_user()
    order = _order_with_item(db, buyer=buyer, vendor=vendor)
    refund = _refund(db, order, vendor_user_id=None)

    rows = list_vendor_refunds(db, vendor)

    assert [r.id for r in rows] == [refund.id]
    assert rows[0].whole_order is True
    assert rows[0].order_number == order.order_number


def test_a_refund_against_this_vendors_part_shows_too(db, make_user):
    from app.controllers.vendor.refunds import list_vendor_refunds

    vendor, buyer = _vendor(db, make_user), make_user()
    order = _order_with_item(db, buyer=buyer, vendor=vendor)
    refund = _refund(db, order, vendor_user_id=vendor.id)

    rows = list_vendor_refunds(db, vendor)

    assert [r.id for r in rows] == [refund.id]
    assert rows[0].whole_order is False


def test_another_vendors_refund_is_not_visible(db, make_user):
    from app.controllers.vendor.refunds import list_vendor_refunds

    mine, theirs, buyer = _vendor(db, make_user), _vendor(db, make_user), make_user()
    their_order = _order_with_item(db, buyer=buyer, vendor=theirs)
    _refund(db, their_order, vendor_user_id=theirs.id)

    assert list_vendor_refunds(db, mine) == []


def test_another_vendors_refund_cannot_be_fetched_by_id(db, make_user):
    """Ownership is re-checked, not trusted from whatever list produced the id."""
    from app.controllers.vendor.refunds import get_vendor_refund

    mine, theirs, buyer = _vendor(db, make_user), _vendor(db, make_user), make_user()
    their_order = _order_with_item(db, buyer=buyer, vendor=theirs)
    refund = _refund(db, their_order, vendor_user_id=theirs.id)

    assert get_vendor_refund(db, mine, refund.id) is None
    assert get_vendor_refund(db, theirs, refund.id) is not None


def test_a_pending_refund_reports_time_left(db, make_user):
    from app.controllers.vendor.refunds import list_vendor_refunds
    from app.core.config import settings

    vendor, buyer = _vendor(db, make_user), make_user()
    order = _order_with_item(db, buyer=buyer, vendor=vendor)
    _refund(db, order, vendor_user_id=vendor.id)

    row = list_vendor_refunds(db, vendor)[0]
    assert row.hours_remaining is not None
    # Just created, so essentially the whole window is left.
    assert 0 < row.hours_remaining <= settings.return_vendor_response_hours


def test_a_settled_refund_has_no_clock(db, make_user):
    from app.controllers.vendor.refunds import list_vendor_refunds

    vendor, buyer = _vendor(db, make_user), make_user()
    order = _order_with_item(db, buyer=buyer, vendor=vendor)
    _refund(db, order, vendor_user_id=vendor.id, status="successful")

    assert list_vendor_refunds(db, vendor)[0].hours_remaining is None
