"""An order from several shops is several parts. What happens to one of them
must not stop, refund or undo the others."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from app.models import (
    FlashSaleEvent,
    FlashSaleEventProduct,
    PlatformLedgerEntry,
    Product,
    ReturnRequest,
    Store,
)
from app.models.service import Booking
from app.services.order_reservation_service import give_back_package
from app.services.service_escrow import money_held
from tests.conftest import requires_db
from tests.test_trips import (  # noqa: F401  (fixtures)
    STAFF,
    _zone,
    basket,
    clean_zones,
    client_as,
    dispatch_on,
    make_rider,
    make_vendor,
    rbac_admin,
    road,
)

pytestmark = requires_db


def _first_part_is_refunded(db, order):
    order.packages[0].vendor_status = "cancelled"
    order.payment_status = "partially_refunded"
    db.flush()


def test_the_other_shop_carries_on_after_one_part_is_refunded(db, basket, road):  # noqa: F811
    _zone(db)
    _, order, owners = basket(grouped=False)
    _first_part_is_refunded(db, order)
    db.get(Store, order.packages[1].store_id).delivery_mode = "odos"
    db.flush()

    answer = road.pack(owners[1], order)

    assert answer.status_code == 200, answer.text
    assert order.packages[1].vendor_status == "ready"
    road.take()
    road.collect()


def _ask_for_return(client, order, item):
    return client.post(
        f"/api/orders/{order.id}/returns",
        json={"order_item_id": str(item.id), "request_type": "refund", "quantity": 1, "reason": "Changed my mind"},
    )


def test_a_part_that_never_arrived_cant_be_returned(db, basket, client_as):  # noqa: F811
    shopper, order, _ = basket(grouped=False)
    _first_part_is_refunded(db, order)
    order.packages[1].vendor_status = "delivered"
    order.packages[1].delivery_confirmed_at = datetime.now(UTC)
    order.status, order.delivery_confirmed_at = "delivered", datetime.now(UTC)
    db.flush()
    cancelled, arrived = (
        next(i for i in order.items if i.vendor_user_id == package.vendor_user_id) for package in order.packages
    )
    client = client_as(shopper)

    assert _ask_for_return(client, order, cancelled).status_code == 400
    accepted = _ask_for_return(client, order, arrived)
    assert accepted.status_code in (200, 201), accepted.text
    # One return at a time, also while the parcel is on its way back.
    db.get(ReturnRequest, uuid.UUID(accepted.json()["id"])).status = "awaiting_return"
    db.flush()
    assert _ask_for_return(client, order, arrived).status_code in (400, 409)


def test_a_cancelled_part_gives_back_its_stock_and_its_flash_pieces(db, basket):  # noqa: F811
    _, order, owners = basket(grouped=False)
    event = FlashSaleEvent(
        slug=f"friday-{uuid.uuid4().hex[:8]}", title="Friday", ends_at=datetime.now(UTC) + timedelta(hours=1),
    )
    db.add(event)
    db.flush()
    item, other = order.items
    db.add(FlashSaleEventProduct(event_id=event.id, product_id=item.product_id, stock_limit=5, units_sold=3))
    item.is_flash_sale, item.flash_sale_event_id = True, event.id
    db.flush()

    give_back_package(db, order, owners[0].id)
    db.flush()

    assert db.get(Product, item.product_id).stock == 6
    assert db.get(Product, other.product_id).stock == 5
    assert db.get(FlashSaleEventProduct, (event.id, item.product_id)).units_sold == 2


def test_staff_move_the_shops_that_are_behind(db, basket, client_as, rbac_admin):  # noqa: F811
    _, order, _ = basket(grouped=False)
    order.packages[0].vendor_status, order.packages[1].vendor_status = "ready", "confirmed"
    order.vendor_status = "confirmed"
    db.flush()
    staff = rbac_admin(STAFF | {"orders.view", "orders.update"})

    answer = client_as(staff).patch(f"/api/admin/orders/{order.id}/status", json={"status": "processing"})

    assert answer.status_code == 200, answer.text
    assert [p.vendor_status for p in order.packages] == ["ready", "processing"]
    assert order.vendor_status == "processing"


def test_money_is_held_only_while_it_is_still_here():
    held = Booking(amount_paid=300.0, payment_status="paid")
    assert money_held(held) == 300.0
    assert money_held(Booking(amount_paid=300.0, payment_status="refunded")) == 0.0
    assert money_held(Booking(amount_paid=300.0, payment_status="paid", earnings_released_at=datetime.now(UTC))) == 0.0


def test_paying_a_rider_leaves_the_books(db):
    from app.controllers.finance_controller import get_or_create_platform_treasury_account, record_rider_payout_paid

    account = get_or_create_platform_treasury_account(db)
    before = account.current_balance
    request_id = uuid.uuid4()
    record_rider_payout_paid(db, request_id=request_id, name="Kofi Mensah", amount=35.0)
    db.flush()

    assert round(before - account.current_balance, 2) == 35.0
    entry = db.query(PlatformLedgerEntry).filter_by(kind="rider_payout_paid").one()
    assert (entry.direction, entry.amount) == ("debit", 35.0)
