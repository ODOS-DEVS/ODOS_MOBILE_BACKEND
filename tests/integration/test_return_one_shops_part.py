"""One shop's part can go back before the rest of the order arrives."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from tests.conftest import requires_db
from tests.integration.test_order_package_settlement import three_shop_order  # noqa: F401

pytestmark = requires_db


def _ask(db, order, item):
    from app.controllers.order_controller import create_return_request
    from app.schemas.order import ReturnRequestCreate

    return create_return_request(
        db,
        order.user,
        order.id,
        ReturnRequestCreate(order_item_id=item.id, request_type="refund", quantity=1, reason="It arrived broken"),
    )


def _deliver(db, order, package):
    from app.services.delivery_lifecycle_service import _complete_package

    _complete_package(
        db, order, package, confirmation_method="customer", actor_role="customer",
        actor_id=order.user_id, event_type="customer_confirmed",
    )
    db.flush()


def _part(order, number):
    package = next(p for p in order.packages if p.package_number == number)
    return package, next(i for i in order.items if i.vendor_user_id == package.vendor_user_id)


def test_only_the_part_that_arrived_can_go_back(db, three_shop_order):  # noqa: F811
    order, _vendors, _fees = three_shop_order
    dress, dress_item = _part(order, 1)
    _shoes, shoes_item = _part(order, 2)
    with pytest.raises(HTTPException) as early:
        _ask(db, order, dress_item)
    assert early.value.status_code == 400

    _deliver(db, order, dress)
    assert order.status != "delivered"
    assert _ask(db, order, dress_item).refund_amount == 400.0
    with pytest.raises(HTTPException):
        _ask(db, order, shoes_item)


def test_a_cancelled_order_takes_no_returns(db, three_shop_order):  # noqa: F811
    order, _vendors, _fees = three_shop_order
    dress, item = _part(order, 1)
    _deliver(db, order, dress)
    order.status = "cancelled"
    db.flush()
    with pytest.raises(HTTPException):
        _ask(db, order, item)


def test_an_early_refund_takes_the_sale_back_and_earns_no_points(db, three_shop_order):  # noqa: F811
    from app.models import LoyaltyTransaction, VendorWallet
    from app.services.return_request_service import apply_return_request_status_change

    order, vendors, _fees = three_shop_order
    dress, item = _part(order, 1)
    _deliver(db, order, dress)
    wallet = db.scalar(select(VendorWallet).where(VendorWallet.vendor_user_id == vendors[0].id))
    paid = wallet.available_balance
    assert paid > 0

    request = _ask(db, order, item)
    for status in ("approved", "refunded"):
        apply_return_request_status_change(
            db, str(request.id), status=status, note=None, refund_amount=None,
            reviewed_by_user_id=None, waive_return=True,
        )
    db.refresh(wallet)
    assert wallet.available_balance < paid - 390  # the goods, less commission; the delivery stays paid

    _deliver(db, order, _part(order, 2)[0])
    _deliver(db, order, _part(order, 3)[0])
    assert order.status == "delivered"
    earned = db.scalar(select(LoyaltyTransaction).where(LoyaltyTransaction.order_id == order.id))
    assert earned.metadata_json["goods_subtotal"] == 150.0
