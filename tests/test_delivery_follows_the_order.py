"""Decision D16: an ODOS delivery follows its order; the courier feature is gated.

BIZ-035  a cancelled order stayed in the courier pool and could be claimed
BIZ-036  an order completed another way left its delivery live
BIZ-037  one rider could hold two deliveries via parallel claims
BIZ-038  a released delivery dropped out of the pool; offer expiry was never scheduled
BIZ-039  "Request ODOS courier" is live with no way to finish a run
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.models import Courier, Delivery, DeliveryOffer, NotificationEvent, Order, User


def _order(db, make_user, *, status="processing", payment_status="paid"):
    shopper = make_user()
    order = Order(order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=shopper.id,
                  subtotal_amount=50.0, total_amount=50.0, address_full_name="T", address_phone="0200000000",
                  address_street="1 Test Street", address_city="Accra", address_region="Greater Accra",
                  payment_type="card", payment_label="Card", status=status, payment_status=payment_status)
    db.add(order)
    db.flush()
    return order


def _courier(db):
    user = User(full_name="Rider", email=f"rider-{uuid.uuid4().hex[:10]}@example.com", role="courier",
                courier_status="approved")
    db.add(user)
    db.flush()
    courier = Courier(user_id=user.id, vehicle_type="bike", is_online=True)
    db.add(courier)
    db.flush()
    return user, courier


def _offered(db, order, *, status="offered", courier=None):
    delivery = Delivery(order_id=order.id, status=status, dropoff_area="Accra",
                        dropoff_address="1 Test Street, Accra", offered_at=datetime.now(UTC),
                        courier_id=courier.id if courier else None)
    db.add(delivery)
    db.flush()
    offer = DeliveryOffer(order_id=order.id, delivery_id=delivery.id, status="open" if status == "offered" else "claimed",
                          sla_deadline=datetime.now(UTC) + timedelta(minutes=15))
    db.add(offer)
    db.flush()
    return delivery, offer


def test_cancelling_an_order_withdraws_its_offer(db, make_user):
    order = _order(db, make_user)
    delivery, offer = _offered(db, order)
    order.status = "cancelled"
    db.flush()
    db.refresh(delivery)
    db.refresh(offer)
    assert delivery.status == "cancelled"
    assert (offer.status, offer.closed_reason) == ("closed", "order_closed")


def test_the_assigned_rider_is_freed_and_told(db, make_user):
    order = _order(db, make_user)
    rider_user, courier = _courier(db)
    delivery, _ = _offered(db, order, status="accepted", courier=courier)
    order.status = "delivered"  # the shopper confirmed with the vendor's own rider
    db.flush()
    db.refresh(delivery)
    assert delivery.status == "cancelled"
    notices = db.scalars(select(NotificationEvent).where(NotificationEvent.user_id == rider_user.id)).all()
    assert [n.kind for n in notices] == ["delivery_cancelled"]


def test_a_parcel_already_collected_is_left_to_the_returns_flow(db, make_user):
    order = _order(db, make_user)
    _, courier = _courier(db)
    delivery, _ = _offered(db, order, status="picked_up", courier=courier)
    order.status = "cancelled"
    db.flush()
    db.refresh(delivery)
    assert delivery.status == "picked_up"


def test_a_closed_order_cannot_be_claimed_or_seen(db, make_user):
    from app.controllers.courier_controller import claim_delivery_offer, list_delivery_pool

    order = _order(db, make_user)
    rider_user, _ = _courier(db)
    _, offer = _offered(db, order)
    # Simulate a row closed by a path that bypassed the session (raw SQL).
    db.execute(Order.__table__.update().where(Order.id == order.id).values(status="cancelled"))
    db.expire_all()
    assert all(o.id != offer.id for o in list_delivery_pool(db, rider_user))
    with pytest.raises(HTTPException) as caught:
        claim_delivery_offer(db, rider_user, offer.id)
    assert caught.value.status_code == 409


def test_one_rider_holds_one_delivery(db, make_user):
    from app.controllers.courier_controller import claim_delivery_offer

    rider_user, courier = _courier(db)
    _offered(db, _order(db, make_user), status="accepted", courier=courier)
    _, offer = _offered(db, _order(db, make_user))
    with pytest.raises(HTTPException) as caught:
        claim_delivery_offer(db, rider_user, offer.id)
    assert caught.value.status_code == 409


def test_request_courier_is_off_by_default(db, make_user):
    from app.controllers.vendor_controller import request_odos_courier
    from app.core.config import settings

    assert settings.courier_dispatch_enabled is False
    vendor = make_user("vendor")
    vendor.vendor_status = "approved"
    with pytest.raises(HTTPException) as caught:
        request_odos_courier(db, vendor, str(uuid.uuid4()))
    assert caught.value.status_code == 409


def test_a_closed_or_unpaid_order_gets_no_delivery(db, make_user):
    from app.services.delivery_dispatch_service import create_delivery_for_order

    actor = make_user("vendor")
    cancelled = _order(db, make_user, status="cancelled")
    _offered(db, cancelled, status="pending_assignment")  # left over from before
    with pytest.raises(HTTPException):
        create_delivery_for_order(db, cancelled, actor=actor)
    unpaid = _order(db, make_user, status="pending_payment", payment_status="pending")
    with pytest.raises(HTTPException):
        create_delivery_for_order(db, unpaid, actor=actor)


def test_offer_expiry_is_scheduled():
    from app.core.celery_app import celery_app

    tasks = {entry["task"] for entry in celery_app.conf.beat_schedule.values()}
    assert "app.tasks.delivery_offer_expiry" in tasks


def test_the_courier_flag_is_readable_by_clients():
    from app.routes.delivery import get_delivery_features

    assert get_delivery_features() == {"courier_dispatch_enabled": False}
