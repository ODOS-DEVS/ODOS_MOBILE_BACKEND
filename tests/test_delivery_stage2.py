"""Delivery stage 2: handover codes, order sync and money, the rider API
additions, realtime payloads, shopper/vendor views and rider payouts.

Runs against the real test database (rolled back per test), like stage 1.
Handover codes are swapped for sentinels (QZ01, QZ02, ...) so "the code never
reaches the rider" can be asserted by searching serialized output -- a real
4-digit code could collide with a timestamp or an id.
"""

from __future__ import annotations

import itertools
import json
import uuid
from datetime import UTC, datetime, timedelta
from io import BytesIO

import pytest
from fastapi import HTTPException
from PIL import Image
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.models import (
    CourierWallet,
    CourierWalletTransaction,
    CourierWithdrawalRequest,
    Delivery,
    DeliveryEvent,
    NotificationEvent,
    VendorWalletTransaction,
)
from tests.conftest import requires_db
from tests.test_delivery_stage1 import (  # noqa: F401  (fixtures)
    DELIVERY_MANAGER,
    DISPATCHER,
    _ready,
    _zone,
    clean_zones,
    client_as,
    dispatch_on,
    make_paid_order,
    make_rider,
    make_vendor,
    rbac_admin,
)

pytestmark = requires_db

SENTINEL = "QZ"
PAYOUTS = {"dashboard.view", "payouts.view", "payouts.approve", "payouts.process"}


@pytest.fixture(autouse=True)
def sentinel_codes(monkeypatch):
    """Every code issued in a test is QZ01, QZ02, ... in order."""
    counter = itertools.count(1)
    monkeypatch.setattr(
        "app.services.delivery_codes.new_code", lambda: f"{SENTINEL}{next(counter):02d}"
    )


@pytest.fixture
def run(db, make_vendor, make_paid_order, make_rider):
    """A shop, a priced zone, a paid order offered to riders, and a rider who
    has claimed it. Returns a namespace of the pieces."""
    from types import SimpleNamespace

    from app.controllers.courier_controller import claim_delivery_offer

    def _make(*, mode="odos", vendor_rider=False, zone=True, fee=15.0):
        vendor_user, store = make_vendor(mode="hybrid" if vendor_rider else mode)
        if zone:
            _zone(db)
        rider_user, courier = make_rider(vendor_id=store.id if vendor_rider else None)
        order = make_paid_order(vendor_user, store)
        from app.services.order_package_service import ensure_packages

        package = ensure_packages(db, order)[0]
        package.delivery_fee = fee
        db.flush()
        offer, delivery = _ready(db, order, vendor_user)
        claim_delivery_offer(db, rider_user, offer.id)
        db.refresh(delivery)
        return SimpleNamespace(
            vendor_user=vendor_user, store=store, rider_user=rider_user, courier=courier,
            order=order, package=package, offer=offer, delivery=delivery,
        )

    return _make


def _pickup_code(delivery) -> str:
    from app.services.delivery_codes import unseal

    return unseal(delivery.pickup_code_cipher)


def _dropoff_code(db, delivery) -> str:
    from app.services.delivery_codes import current_attempt, unseal

    return unseal(current_attempt(db, delivery).dropoff_code_cipher)


def _verify_pickup(db, r):
    from app.controllers.courier_controller import verify_pickup

    return verify_pickup(db, r.rider_user, r.delivery.id, _pickup_code(r.delivery))


def _verify_dropoff(db, r):
    from app.controllers.courier_controller import verify_dropoff

    return verify_dropoff(db, r.rider_user, r.delivery.id, _dropoff_code(db, r.delivery))


def _credits(db, delivery) -> list[CourierWalletTransaction]:
    return list(
        db.scalars(
            select(CourierWalletTransaction).where(
                CourierWalletTransaction.delivery_id == delivery.id,
                CourierWalletTransaction.kind == "delivery_settlement",
            )
        ).all()
    )


def _vendor_settlements(db, order) -> list[VendorWalletTransaction]:
    return list(
        db.scalars(
            select(VendorWalletTransaction).where(
                VendorWalletTransaction.order_id == order.id,
                VendorWalletTransaction.kind == "sale_settlement",
            )
        ).all()
    )


# --------------------------------------------------------------------------
# Codes never reach the rider
# --------------------------------------------------------------------------


def test_codes_never_appear_in_any_rider_payload(db, run, client_as):
    from app.services import delivery_realtime as rt

    r = run()
    rider = client_as(r.rider_user)
    seen: list[str] = []

    def grab(*responses):
        for res in responses:
            assert res.status_code in (200, 201, 204), res.text
            seen.append(res.text)

    base = f"/api/courier/deliveries/{r.delivery.id}"
    grab(
        rider.get("/api/courier/deliveries/active"),
        rider.get(base),
        rider.get("/api/courier/pool"),
        rider.get("/api/courier/home"),
        rider.get("/api/courier/earnings?period=week"),
        rider.get("/api/courier/me"),
        rider.post(f"{base}/start-pickup"),
        rider.post(f"{base}/arrive-at-pickup"),
    )
    pickup = _pickup_code(r.delivery)
    assert pickup.startswith(SENTINEL)
    grab(rider.post(f"{base}/verify-pickup", json={"code": pickup}))
    db.refresh(r.delivery)
    dropoff = _dropoff_code(db, r.delivery)
    assert dropoff.startswith(SENTINEL) and dropoff != pickup
    grab(
        rider.get("/api/courier/deliveries/active"),
        rider.get(base),
        rider.post(f"{base}/start-dropoff"),
        rider.post(f"{base}/arrive-at-customer"),
        rider.get(base),
    )
    grab(rider.post(f"{base}/verify-dropoff", json={"code": dropoff}))
    grab(
        rider.get(base),
        rider.get("/api/courier/deliveries/history"),
        rider.get("/api/courier/wallet/transactions"),
        rider.get("/api/courier/wallet/withdrawals"),
        rider.get("/api/courier/earnings?period=day"),
        rider.get("/api/courier/home"),
    )
    for text in seen:
        assert SENTINEL not in text

    # The rider's notifications never carry one either.
    for event in db.scalars(
        select(NotificationEvent).where(NotificationEvent.user_id == r.rider_user.id)
    ).all():
        assert SENTINEL not in f"{event.title} {event.body}"
    # ...but the shopper did get their drop-off code, in-app.
    shopper_notes = db.scalars(
        select(NotificationEvent).where(
            NotificationEvent.user_id == r.order.user_id, NotificationEvent.kind == "delivery_code"
        )
    ).all()
    assert any(dropoff in n.body for n in shopper_notes)

    # Realtime frames and offer pushes, every kind.
    db.refresh(r.delivery)
    messages, pushes = rt.resolve(
        db,
        [
            ("status_changed", r.delivery.id, "picked_up", r.delivery.status),
            ("offered", r.offer.id),
            ("offer_closed", r.offer.id),
            ("assigned", r.delivery.id, "claim"),
            ("code_locked", r.delivery.id, "pickup"),
        ],
    )
    blob = json.dumps([m[2] for m in messages] + pushes, default=str)
    assert SENTINEL not in blob
    for builder_payload in (
        rt.status_changed_payload(r.delivery, "x"),
        rt.assigned_payload(r.delivery, by="admin"),
        rt.code_locked_payload(r.delivery, "dropoff"),
    ):
        assert SENTINEL not in json.dumps(builder_payload, default=str)
        assert "address" not in json.dumps(builder_payload)


def test_rider_sees_customer_only_after_pickup(db, run):
    from app.controllers.courier_controller import fetch_active_delivery

    r = run()
    before = fetch_active_delivery(db, r.rider_user).model_dump()
    assert before["dropoff"]["area"] == "Accra, Greater Accra"
    for key in ("address", "lat", "lng", "customer_first_name", "customer_phone"):
        assert before["dropoff"][key] is None
    assert before["dropoff_address"] is None and before["customer_name"] is None
    assert before["pickup"]["name"] == r.store.title
    assert before["step"] == {"index": 1, "label": "Head to the shop"}
    assert before["code_attempts_left"] == {"pickup": 5, "dropoff": None}
    assert "verify_pickup" in before["allowed_intents"]
    assert "verify_dropoff" not in before["allowed_intents"]
    assert before["package"] == {
        "item_count": 2, "size_hint": "small", "items": [{"title": "Thing", "quantity": 2, "detail": None}]
    }

    _verify_pickup(db, r)
    after = fetch_active_delivery(db, r.rider_user).model_dump()
    assert after["status"] == "picked_up"
    assert after["dropoff"]["address"].startswith("7 Oxford Street")
    assert after["dropoff"]["customer_first_name"] == "Ama"
    assert after["dropoff"]["customer_phone"] == "0201234567"
    assert after["step"]["index"] == 3
    assert after["code_attempts_left"] == {"pickup": 5, "dropoff": 5}
    assert {"verify_dropoff", "dropoff_photo"} <= set(after["allowed_intents"])


# --------------------------------------------------------------------------
# Wrong codes, locking, admin reset
# --------------------------------------------------------------------------


def test_wrong_pickup_code_counts_down_and_locks_at_five(db, run, client_as):
    r = run()
    rider = client_as(r.rider_user)
    url = f"/api/courier/deliveries/{r.delivery.id}/verify-pickup"
    for left in (4, 3, 2, 1):
        res = rider.post(url, json={"code": "0000"})
        assert res.status_code == 422
        assert res.json()["attempts_left"] == left and res.json()["locked"] is False
    res = rider.post(url, json={"code": "0000"})
    assert res.status_code == 422 and res.json() == {
        "detail": res.json()["detail"], "attempts_left": 0, "locked": True,
    }
    db.refresh(r.delivery)
    assert r.delivery.pickup_code_locked_at is not None
    assert r.delivery.status == "accepted"
    # Locked: even the right code is refused now.
    res = rider.post(url, json={"code": _pickup_code(r.delivery)})
    assert res.status_code == 422 and res.json()["locked"] is True
    events = [e.event for e in db.scalars(
        select(DeliveryEvent).where(DeliveryEvent.delivery_id == r.delivery.id)
    ).all()]
    assert events.count("code_mismatch") == 5 and events.count("code_locked") == 1
    # The vendor no longer sees a code that can't be used.
    from app.controllers.vendor_controller import get_vendor_order

    held = get_vendor_order(db, r.vendor_user, str(r.order.id)).delivery
    assert held.pickup_code is None and held.code_attempts_left == 0


def test_admin_reset_issues_a_new_code_and_unlocks(db, run, client_as, rbac_admin):
    from app.controllers.courier_controller import verify_pickup
    from app.services.delivery_handover_service import HandoverCodeRejected

    r = run()
    first = _pickup_code(r.delivery)
    for _ in range(5):
        with pytest.raises(HandoverCodeRejected):
            verify_pickup(db, r.rider_user, r.delivery.id, "9999")
    url = f"/api/admin/delivery/deliveries/{r.delivery.id}"
    # Reset needs delivery.assign: view-only staff are refused.
    viewer = client_as(rbac_admin({"dashboard.view", "delivery.view"}))
    assert viewer.post(f"{url}/reset-code", json={"which": "pickup"}).status_code == 403
    dispatcher = client_as(rbac_admin(DISPATCHER))
    detail = dispatcher.get(url).json()
    assert detail["proof"]["pickup_code"] == {
        "attempts_left": 0, "failed_attempts": 5, "locked": True,
        "locked_at": detail["proof"]["pickup_code"]["locked_at"],
    }
    assert "reset_pickup_code" in detail["allowed_actions"]
    assert SENTINEL not in json.dumps(detail)

    res = dispatcher.post(f"{url}/reset-code", json={"which": "pickup"})
    assert res.status_code == 200, res.text
    assert res.json()["proof"]["pickup_code"]["locked"] is False
    db.refresh(r.delivery)
    second = _pickup_code(r.delivery)
    assert second != first and r.delivery.pickup_code_failed_attempts == 0
    assert dispatcher.post(f"{url}/reset-code", json={"which": "dropoff"}).status_code == 409

    verify_pickup(db, r.rider_user, r.delivery.id, second)
    db.refresh(r.delivery)
    assert r.delivery.status == "picked_up"


def test_wrong_dropoff_code_locks_and_dropoff_reset_renotifies_shopper(db, run, rbac_admin):
    from app.controllers.admin_delivery_controller import reset_code
    from app.controllers.courier_controller import verify_dropoff
    from app.services.delivery_handover_service import HandoverCodeRejected

    r = run()
    _verify_pickup(db, r)
    old = _dropoff_code(db, r.delivery)
    lefts = []
    for _ in range(5):
        with pytest.raises(HandoverCodeRejected) as exc:
            verify_dropoff(db, r.rider_user, r.delivery.id, "1111")
        lefts.append(exc.value.attempts_left)
    assert lefts == [4, 3, 2, 1, 0] and exc.value.locked
    db.refresh(r.delivery)
    assert r.delivery.status == "picked_up"

    reset_code(db, rbac_admin(DISPATCHER), r.delivery.id, "dropoff")
    new = _dropoff_code(db, r.delivery)
    assert new != old
    notes = db.scalars(
        select(NotificationEvent).where(
            NotificationEvent.user_id == r.order.user_id, NotificationEvent.kind == "delivery_code"
        )
    ).all()
    assert any(new in n.body for n in notes)
    verify_dropoff(db, r.rider_user, r.delivery.id, new)
    db.refresh(r.delivery)
    assert r.delivery.status == "delivered"


def test_rider_still_cannot_complete_by_intent(db, run, client_as):
    r = run()
    rider = client_as(r.rider_user)
    base = f"/api/courier/deliveries/{r.delivery.id}"
    for path in ("complete-pickup", "complete-delivery"):
        assert rider.post(f"{base}/{path}").status_code in (404, 405)


def test_other_rider_cannot_verify(db, run, make_rider, client_as):
    r = run()
    other_user, _ = make_rider()
    res = client_as(other_user).post(
        f"/api/courier/deliveries/{r.delivery.id}/verify-pickup",
        json={"code": _pickup_code(r.delivery)},
    )
    assert res.status_code == 404


# --------------------------------------------------------------------------
# Happy paths and order sync
# --------------------------------------------------------------------------


def test_verify_pickup_walks_the_steps_and_puts_the_package_out(db, run):
    r = run()
    assert r.delivery.status == "accepted"  # rider never tapped "arrived"
    _verify_pickup(db, r)
    db.refresh(r.delivery)
    db.refresh(r.package)
    db.refresh(r.order)
    assert r.delivery.status == "picked_up"
    assert r.delivery.pickup_verified_at is not None and r.delivery.arrived_at_pickup_at is not None
    assert r.delivery.pickup_code_cipher is None  # spent
    assert r.package.delivery_status == "out_for_delivery"
    assert r.package.vendor_status == "out_for_delivery"
    assert r.package.auto_release_at is not None
    assert r.order.courier_picked_up_at is not None
    events = [e.event for e in db.scalars(
        select(DeliveryEvent).where(DeliveryEvent.delivery_id == r.delivery.id)
        .order_by(DeliveryEvent.occurred_at.asc())
    ).all()]
    assert events[-3:] == ["arrive_at_pickup", "begin_pickup_verification", "complete_pickup"]


def test_verify_dropoff_delivers_settles_and_credits_once(db, run):
    from app.controllers.courier_controller import verify_dropoff
    from app.services.delivery_lifecycle_service import _complete_package, confirm_delivery_by_customer
    from app.services.delivery_settlement_service import credit_courier_for_delivery

    r = run()
    _verify_pickup(db, r)
    _verify_dropoff(db, r)
    for obj in (r.delivery, r.package, r.order, r.courier):
        db.refresh(obj)
    assert r.delivery.status == "delivered" and r.delivery.dropoff_verified_at is not None
    assert r.package.delivery_status == "delivered"
    assert r.package.confirmation_method == "courier_code"
    assert r.order.status == "delivered"
    assert r.courier.total_deliveries == 1
    assert len(_vendor_settlements(db, r.order)) == 1
    credits = _credits(db, r.delivery)
    assert len(credits) == 1 and credits[0].amount == r.delivery.rider_pay_amount
    wallet = db.scalar(select(CourierWallet).where(CourierWallet.courier_id == r.courier.id))
    assert wallet.available_balance == r.delivery.rider_pay_amount

    # Every replay is a no-op: the code again, the shopper confirming, the
    # completion path, the credit itself.
    with pytest.raises(HTTPException) as replay:
        verify_dropoff(db, r.rider_user, r.delivery.id, "QZ02")
    assert replay.value.status_code == 409
    confirm_delivery_by_customer(db, r.order.user, str(r.order.id))
    _complete_package(
        db, r.order, r.package, confirmation_method="admin_override", actor_role="admin",
        actor_id=None, event_type="ADMIN_OVERRIDE",
    )
    assert credit_courier_for_delivery(db, r.delivery) is None
    db.flush()
    assert len(_credits(db, r.delivery)) == 1
    assert len(_vendor_settlements(db, r.order)) == 1
    db.refresh(r.courier)
    assert r.courier.total_deliveries == 1


def test_the_database_refuses_a_second_credit_for_one_delivery(db, run):
    r = run()
    _verify_pickup(db, r)
    _verify_dropoff(db, r)
    credit = _credits(db, r.delivery)[0]
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(
            CourierWalletTransaction(
                wallet_id=credit.wallet_id, courier_id=credit.courier_id,
                order_id=credit.order_id, delivery_id=credit.delivery_id,
                kind="delivery_settlement", title="dup", amount=1, balance_after=1,
            )
        )
        db.flush()


def test_odos_fleet_package_leaves_the_fee_with_odos(db, run):
    r = run(fee=15.0)
    _verify_pickup(db, r)
    _verify_dropoff(db, r)
    (settlement,) = _vendor_settlements(db, r.order)
    assert not settlement.delivery_fee_amount
    assert settlement.amount == pytest.approx(settlement.gross_amount - settlement.commission_amount)


def test_vendor_fleet_keeps_the_fee_and_gets_no_odos_credit(db, run):
    r = run(vendor_rider=True, fee=15.0)
    assert r.delivery.fleet == "vendor"
    _verify_pickup(db, r)
    _verify_dropoff(db, r)
    db.refresh(r.delivery)
    assert r.delivery.status == "delivered"
    (settlement,) = _vendor_settlements(db, r.order)
    assert settlement.delivery_fee_amount == pytest.approx(15.0)
    assert _credits(db, r.delivery) == []
    assert db.scalar(select(CourierWallet).where(CourierWallet.courier_id == r.courier.id)) is None


def test_pay_missing_is_flagged_not_credited(db, run, client_as, rbac_admin):
    r = run(zone=False)
    assert r.delivery.rider_pay_amount is None
    _verify_pickup(db, r)
    _verify_dropoff(db, r)
    assert _credits(db, r.delivery) == []
    assert db.scalar(
        select(DeliveryEvent.id).where(
            DeliveryEvent.delivery_id == r.delivery.id, DeliveryEvent.event == "pay_missing"
        )
    )
    admin = client_as(rbac_admin(DISPATCHER))
    assert admin.get("/api/admin/delivery/overview").json()["pay_missing_count"] >= 1
    settlement = admin.get(f"/api/admin/delivery/deliveries/{r.delivery.id}").json()["settlement"]
    assert settlement == {
        "paid_by": "odos", "rider_credited": False, "credited_amount": None,
        "credited_at": None, "pay_missing": True,
        "failed_trip_review": None, "failed_trip_amount": None, "arrival_distance_m": None,
    }


def test_a_photo_the_storage_drops_can_be_sent_again(db, run, client_as, monkeypatch):
    from app.services import media_service

    def dropped(*args, **kwargs):
        raise media_service.requests.exceptions.ChunkedEncodingError("Connection reset by peer")

    monkeypatch.setattr(media_service.requests, "post", dropped)
    for name, value in {
        "s3_bucket": "", "cloudinary_cloud_name": "test", "cloudinary_api_key": "test", "cloudinary_api_secret": "test",
    }.items():
        monkeypatch.setattr(media_service.settings, name, value)
    r = run()
    _verify_pickup(db, r)
    photo = BytesIO()
    Image.new("RGB", (64, 64), "white").save(photo, "JPEG")
    res = client_as(r.rider_user).post(
        f"/api/courier/deliveries/{r.delivery.id}/dropoff-photo",
        files={"photo": ("door.jpg", photo.getvalue(), "image/jpeg")},
    )
    assert res.status_code == 502, res.text
    assert "try again" in res.json()["detail"]
    db.refresh(r.delivery)
    assert r.delivery.dropoff_photo_key is None and r.delivery.status != "customer_unavailable"


def test_photo_drop_then_shopper_confirms_pays_the_rider(db, run, client_as, monkeypatch):
    async def fake_store(upload, folder):
        return f"s3:odos/{folder}/abc/proof.jpg"

    monkeypatch.setattr("app.services.media_service.save_private_document_upload", fake_store)
    from app.services.delivery_lifecycle_service import confirm_delivery_by_customer

    r = run()
    _verify_pickup(db, r)
    rider = client_as(r.rider_user)
    res = rider.post(
        f"/api/courier/deliveries/{r.delivery.id}/dropoff-photo",
        files={"photo": ("door.jpg", b"\xff\xd8\xff\xe0jpeg", "image/jpeg")},
        data={"note": "Left with the gateman"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "customer_unavailable"
    db.refresh(r.delivery)
    assert r.delivery.dropoff_photo_key and _credits(db, r.delivery) == []

    confirm_delivery_by_customer(db, r.order.user, str(r.order.id))
    db.refresh(r.delivery)
    assert r.delivery.status == "delivered"
    assert len(_credits(db, r.delivery)) == 1


def test_re_attempt_gets_a_new_code(db, run, client_as):
    r = run()
    _verify_pickup(db, r)
    first = _dropoff_code(db, r.delivery)
    rider = client_as(r.rider_user)
    base = f"/api/courier/deliveries/{r.delivery.id}"
    assert rider.post(f"{base}/arrive-at-customer").status_code == 200
    assert rider.post(f"{base}/report-customer-unavailable", json={"reason": "no answer"}).status_code == 200
    assert rider.post(f"{base}/start-dropoff").status_code == 200
    db.refresh(r.delivery)
    second = _dropoff_code(db, r.delivery)
    assert second != first
    res = rider.post(f"{base}/verify-dropoff", json={"code": first})
    assert res.status_code == 422


# --------------------------------------------------------------------------
# Shopper and vendor views
# --------------------------------------------------------------------------


def test_shopper_sees_their_code_only_while_it_matters(db, run, client_as, make_user):
    from app.services.delivery_views import attach_shopper_deliveries

    r = run()
    shopper = client_as(r.order.user)

    def package_delivery():
        res = shopper.get(f"/api/orders/{r.order.id}")
        assert res.status_code == 200, res.text
        return res.json()["packages"][0]["delivery"]

    accepted = package_delivery()
    assert accepted["status"] == "accepted" and accepted["dropoff_code"] is None
    assert accepted["rider_first_name"] == "Kofi" and accepted["rider_phone"] is None
    assert accepted["step_label"] == "Rider is heading to the shop"

    _verify_pickup(db, r)
    out = package_delivery()
    assert out["dropoff_code"] == _dropoff_code(db, r.delivery)
    assert out["rider_phone"] is not None and out["vehicle_type"] == "motorbike"

    # Not the owner: no code, even handed the order directly.
    db.refresh(r.order)
    attach_shopper_deliveries(db, r.order, make_user())
    assert r.order.packages[0].delivery.dropoff_code is None
    # Someone else's order is not found at all.
    assert client_as(make_user()).get(f"/api/orders/{r.order.id}").status_code == 404

    _verify_dropoff(db, r)
    shopper = client_as(r.order.user)  # overrides are global: be the shopper again
    done = package_delivery()
    assert done["status"] == "delivered" and done["dropoff_code"] is None and done["rider_phone"] is None


def test_vendor_sees_pickup_code_only_in_the_pickup_window(db, make_vendor, make_paid_order, make_rider):
    from app.controllers.courier_controller import claim_delivery_offer
    from app.controllers.vendor_controller import get_vendor_order

    vendor_user, store = make_vendor(mode="odos")
    _zone(db)
    order = make_paid_order(vendor_user, store)
    offer, delivery = _ready(db, order, vendor_user)
    waiting = get_vendor_order(db, vendor_user, str(order.id)).delivery
    assert waiting.pickup_code is None and waiting.code_attempts_left is None

    rider_user, _ = make_rider()
    claim_delivery_offer(db, rider_user, offer.id)
    db.refresh(delivery)
    held = get_vendor_order(db, vendor_user, str(order.id)).delivery
    assert held.pickup_code == _pickup_code(delivery) and held.code_attempts_left == 5

    from app.controllers.courier_controller import verify_pickup

    verify_pickup(db, rider_user, delivery.id, held.pickup_code)
    after = get_vendor_order(db, vendor_user, str(order.id)).delivery
    assert after.status == "picked_up" and after.pickup_code is None


# --------------------------------------------------------------------------
# Offers: decline
# --------------------------------------------------------------------------


def test_decline_hides_the_offer_for_that_rider_only(db, make_vendor, make_paid_order, make_rider, client_as):
    from app.controllers.courier_controller import list_delivery_pool

    vendor_user, store = make_vendor(mode="odos")
    _zone(db)
    offer, delivery = _ready(db, make_paid_order(vendor_user, store), vendor_user)
    picky_user, _ = make_rider()
    other_user, _ = make_rider()
    assert offer.id in {o.id for o in list_delivery_pool(db, picky_user)}

    res = client_as(picky_user).post(f"/api/courier/offers/{offer.id}/decline", json={"reason": "Too far"})
    assert res.status_code == 200 and res.json() == {"offer_id": str(offer.id), "declined": True}
    # Idempotent.
    assert client_as(picky_user).post(f"/api/courier/offers/{offer.id}/decline").status_code == 200

    assert offer.id not in {o.id for o in list_delivery_pool(db, picky_user)}
    assert offer.id in {o.id for o in list_delivery_pool(db, other_user)}
    db.refresh(offer)
    assert offer.status == "open"
    declines = db.scalars(
        select(DeliveryEvent).where(
            DeliveryEvent.delivery_id == delivery.id, DeliveryEvent.event == "offer_declined"
        )
    ).all()
    assert len(declines) == 1 and declines[0].context["reason"] == "Too far"


# --------------------------------------------------------------------------
# Earnings and home
# --------------------------------------------------------------------------


def _delivered(db, order, courier, *, pay, bonus=0.0, when):
    delivery = Delivery(
        order_id=order.id, courier_id=courier.id, status="delivered", fleet="odos",
        rider_pay_amount=pay, delivered_at=when,
        rider_pay_breakdown={"base": "8.00", "bonus": f"{bonus:.2f}"},
    )
    db.add(delivery)
    db.flush()
    return delivery


def test_earnings_day_and_week(db, make_rider, make_order, client_as):
    from app.services.courier_wallet_service import period_bounds

    rider_user, courier = make_rider()
    now = datetime.now(UTC)
    week_start, _ = period_bounds("week")
    _delivered(db, make_order(), courier, pay=20.0, bonus=3.0, when=now)
    _delivered(db, make_order(), courier, pay=12.5, when=now)
    earlier = datetime.combine(week_start, datetime.min.time(), tzinfo=UTC) + timedelta(hours=9)
    if earlier.date() != now.date():
        _delivered(db, make_order(), courier, pay=10.0, when=earlier)
    _delivered(db, make_order(), courier, pay=99.0, when=now - timedelta(days=40))  # outside both

    rider = client_as(rider_user)
    day = rider.get("/api/courier/earnings?period=day").json()
    assert day["period"] == "day" and day["from"] == day["to"] == now.date().isoformat()
    assert day["total"] == 32.5 and day["bonus"] == 3 and day["delivery_pay"] == 29.5
    assert day["tips"] == 0 and day["deliveries"] == 2 and day["online_minutes"] is None
    assert day["series"] == [{"date": now.date().isoformat(), "amount": 32.5, "deliveries": 2}]
    assert set(day["wallet"]) == {"balance", "withdrawable", "pending_withdrawals", "minimum_withdrawal"}

    week = rider.get("/api/courier/earnings?period=week").json()
    assert len(week["series"]) == 7 and week["from"] == week_start.isoformat()
    expected = 42.5 if earlier.date() != now.date() else 32.5
    assert week["total"] == expected
    assert sum(p["amount"] for p in week["series"]) == pytest.approx(expected)
    assert rider.get("/api/courier/earnings?period=year").status_code == 422

    home = rider.get("/api/courier/home").json()
    assert home["today"] == {"earnings": 32.5, "deliveries": 2, "online_minutes": None}
    assert home["is_online"] is True and home["active_delivery_id"] is None
    assert isinstance(home["open_offers_count"], int)


def test_home_warns_about_an_expiring_licence(db, make_rider, client_as):
    from app.models import CourierApplication, CourierStatus, VehicleType

    rider_user, _ = make_rider()
    db.add(
        CourierApplication(
            user_id=rider_user.id, status=CourierStatus.APPROVED, full_name="Kofi",
            phone_number="0241112222", vehicle_type=VehicleType.MOTORBIKE,
            region="Greater Accra", city="Accra",
            licence_expires_at=(datetime.now(UTC) + timedelta(days=10)).date(),
        )
    )
    db.flush()
    notices = client_as(rider_user).get("/api/courier/home").json()["notices"]
    assert any(n["kind"] == "licence_expiring" and n["action"] == "update_documents" for n in notices)


# --------------------------------------------------------------------------
# Wallet and payouts
# --------------------------------------------------------------------------


def _fund(db, courier, amount):
    from app.services.delivery_settlement_service import lock_courier_wallet

    wallet = lock_courier_wallet(db, courier.id)
    wallet.available_balance = amount
    wallet.lifetime_earnings = amount
    db.flush()
    return wallet


def test_withdrawal_holds_balance_and_admin_decides(db, make_rider, client_as, rbac_admin, make_vendor):
    rider_user, courier = make_rider()
    wallet = _fund(db, courier, 50.0)
    rider = client_as(rider_user)
    url = "/api/courier/wallet/withdrawals"

    too_small = rider.post(url, json={"amount": 5, "momo_number": "0244123456", "network": "mtn"})
    assert too_small.status_code == 400
    too_big = rider.post(url, json={"amount": 80, "momo_number": "0244123456", "network": "mtn"})
    assert too_big.status_code == 400
    assert rider.post(url, json={"amount": 10, "momo_number": "0244123456", "network": "vodafone"}).status_code == 422

    res = rider.post(url, json={"amount": 30, "momo_number": "024 412 3456", "network": "mtn"})
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["status"] == "pending" and body["amount"] == 30 and body["network"] == "mtn"
    assert body["momo_number_masked"].endswith("3456") and "0244" not in body["momo_number_masked"]
    db.refresh(wallet)
    assert wallet.available_balance == 20 and wallet.pending_withdrawal_balance == 30
    listed = rider.get(url).json()
    assert listed["items"][0]["id"] == body["id"] and listed["has_more"] is False
    kinds = [t["kind"] for t in rider.get("/api/courier/wallet/transactions").json()["items"]]
    assert "withdrawal_requested" in kinds

    # Permissions: the vendor payout flow's codes.
    dispatcher = client_as(rbac_admin(DISPATCHER))
    assert dispatcher.get("/api/admin/delivery/payouts").status_code == 403
    approver = client_as(rbac_admin({"dashboard.view", "payouts.view", "payouts.approve"}))
    pending = approver.get("/api/admin/delivery/payouts?status=pending").json()
    item = next(i for i in pending["items"] if i["id"] == body["id"])
    assert item["momo_number"] is None  # only payouts.process sees the full number
    assert pending["total"] >= 1
    approved = approver.post(f"/api/admin/delivery/payouts/{body['id']}/approve")
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    assert approver.post(
        f"/api/admin/delivery/payouts/{body['id']}/mark-paid", json={"reference": "MP123456"}
    ).status_code == 403

    payer_user = rbac_admin(PAYOUTS)
    payer = client_as(payer_user)
    full = payer.get("/api/admin/delivery/payouts?status=approved").json()
    assert next(i for i in full["items"] if i["id"] == body["id"])["momo_number"] == "0244123456"
    paid = payer.post(f"/api/admin/delivery/payouts/{body['id']}/mark-paid", json={"reference": "MP123456"})
    assert paid.status_code == 200, paid.text
    assert paid.json()["status"] == "paid" and paid.json()["reference"] == "MP123456"
    assert payer.post(f"/api/admin/delivery/payouts/{body['id']}/reject", json={"reason": "late"}).status_code == 409
    db.refresh(wallet)
    assert wallet.pending_withdrawal_balance == 0 and wallet.total_withdrawn == 30

    # Reject returns the hold. (Dependency overrides are global, so each actor
    # gets a fresh client before acting.)
    rider = client_as(rider_user)
    second = rider.post(url, json={"amount": 15, "momo_number": "0244123456", "network": "telecel"}).json()
    db.refresh(wallet)
    assert wallet.available_balance == 5
    payer = client_as(payer_user)
    rejected = payer.post(
        f"/api/admin/delivery/payouts/{second['id']}/reject", json={"reason": "Name mismatch"}
    )
    assert rejected.status_code == 200 and rejected.json()["admin_note"] == "Name mismatch"
    db.refresh(wallet)
    assert wallet.available_balance == 20 and wallet.pending_withdrawal_balance == 0
    request = db.get(CourierWithdrawalRequest, uuid.UUID(second["id"]))
    assert request.status == "rejected"

    # A shop's own rider has no ODOS wallet to withdraw from.
    _, store = make_vendor()
    vendor_rider_user, _ = make_rider(vendor_id=store.id)
    assert client_as(vendor_rider_user).post(
        url, json={"amount": 10, "momo_number": "0244123456", "network": "mtn"}
    ).status_code == 403


# --------------------------------------------------------------------------
# Rider documents
# --------------------------------------------------------------------------


def test_documents_are_private_and_admin_reads_need_manage_personnel(
    db, client_as, make_user, rbac_admin, monkeypatch
):
    stored: dict[str, bytes] = {}

    async def fake_store(upload, folder):
        key = f"s3:odos/{folder}/{uuid.uuid4().hex}/{upload.filename}"
        stored[key] = await upload.read()
        return key

    async def fake_fetch(key):
        return stored[key], "image/jpeg"

    monkeypatch.setattr("app.services.media_service.save_private_document_upload", fake_store)
    monkeypatch.setattr("app.services.media_service.fetch_private_document", fake_fetch)

    applicant = make_user()
    me = client_as(applicant)
    res = me.post(
        "/api/courier/application/documents",
        data={"kind": "id_front"},
        files={"file": ("card.jpg", b"front-bytes", "image/jpeg")},
    )
    assert res.status_code == 200, res.text
    key = res.json()["key"]
    assert res.json()["kind"] == "id_front" and key.startswith("s3:")
    assert not key.startswith("http") and str(applicant.id) in key
    assert me.post(
        "/api/courier/application/documents", data={"kind": "passport"},
        files={"file": ("x.jpg", b"x", "image/jpeg")},
    ).status_code == 422

    form = {
        "full_name": "Yaw Rider", "phone_number": "0245550001", "vehicle_type": "motorbike",
        "region": "Greater Accra", "city": "Accra",
    }
    stolen = me.post("/api/courier/application", json={**form, "id_front_document_key": "s3:odos/couriers/documents/someone-else/x/y.jpg"})
    assert stolen.status_code == 422
    applied = me.post("/api/courier/application", json={**form, "id_front_document_key": key})
    assert applied.status_code == 200, applied.text
    assert applied.json()["documents"] == ["id_front"]
    app_id = applied.json()["id"]

    url = f"/api/admin/delivery/applications/{app_id}"
    dispatcher = client_as(rbac_admin(DISPATCHER))
    assert dispatcher.get(f"{url}/documents/id_front").status_code == 403
    assert dispatcher.get(url).json()["documents"] == []
    manager = client_as(rbac_admin(DELIVERY_MANAGER))
    assert manager.get(url).json()["documents"] == ["id_front"]
    doc = manager.get(f"{url}/documents/id_front")
    assert doc.status_code == 200 and doc.content == b"front-bytes"
    assert doc.headers["cache-control"] == "no-store"
    assert "attachment" in doc.headers["content-disposition"]
    assert manager.get(f"{url}/documents/selfie").status_code == 404


# --------------------------------------------------------------------------
# Realtime
# --------------------------------------------------------------------------


def test_offer_frame_is_the_redacted_pool_offer(db, make_vendor, make_paid_order, make_rider):
    from app.services import delivery_realtime as rt

    vendor_user, store = make_vendor(mode="odos")
    _zone(db)
    online_user, _ = make_rider()
    offline_user, _ = make_rider(online=False)
    _, other_store = make_vendor()
    shop_rider_user, _ = make_rider(vendor_id=other_store.id)
    offer, _ = _ready(db, make_paid_order(vendor_user, store), vendor_user)

    messages, _ = rt.resolve(db, [("offered", offer.id)])
    (recipients, event_type, payload), = messages
    assert event_type == "delivery.offered"
    assert str(online_user.id) in recipients
    assert str(offline_user.id) not in recipients and str(shop_rider_user.id) not in recipients
    # Ids and times are random digits, which can spell a house number by chance.
    text = json.dumps({k: v for k, v in payload.items() if not k.endswith(("id", "_at", "_deadline"))})
    for leaked in ("Oxford", "Ama", "0201234567", "120"):
        assert leaked not in text
    assert payload["dropoff_area"] == "Accra, Greater Accra"
    assert payload["pickup_latitude"] == store.latitude
    assert payload["pickup_longitude"] == store.longitude
    assert "dropoff_latitude" not in payload and "dropoff_longitude" not in payload


def test_status_change_reaches_rider_shop_shopper_and_staff(db, run, rbac_admin):
    from app.services import delivery_realtime as rt

    staff = rbac_admin(DISPATCHER)
    r = run()
    messages, _ = rt.resolve(db, [("status_changed", r.delivery.id, "offered", "accepted")])
    (recipients, event_type, payload), = messages
    assert event_type == "delivery.status_changed"
    assert {str(r.rider_user.id), str(r.vendor_user.id), str(r.order.user_id), str(staff.id)} <= set(recipients)
    assert payload["status"] == "accepted" and payload["step"]["index"] == 1

    # Queued by the transition itself and cleared on commit.
    db.info.pop("delivery_realtime_outbox", None)
    _verify_pickup(db, r)
    assert "delivery_realtime_outbox" not in db.info



def test_two_concurrent_settlements_credit_the_rider_once(engine):
    """Real separate connections racing to credit one delivery: the wallet
    lock (then look) lets exactly one through."""
    import threading

    from sqlalchemy import delete
    from sqlalchemy.orm import Session

    from app.models import Courier, Order, User
    from app.services.delivery_settlement_service import credit_courier_for_delivery

    with Session(bind=engine) as setup:
        buyer = User(full_name="Race Buyer", email=f"race-b-{uuid.uuid4().hex[:10]}@example.com")
        rider = User(
            full_name="Race Rider", email=f"race-r-{uuid.uuid4().hex[:10]}@example.com",
            role="courier", courier_status="approved",
        )
        setup.add_all([buyer, rider])
        setup.flush()
        courier = Courier(user_id=rider.id, vehicle_type="motorbike")
        order = Order(
            order_number=f"ORD-{uuid.uuid4().hex[:10].upper()}", user_id=buyer.id,
            subtotal_amount=50, total_amount=50, address_full_name="Race Buyer",
            address_phone="0200000000", address_street="1 Test Street", address_city="Accra",
            address_region="Greater Accra", payment_type="card", payment_label="Card",
        )
        setup.add_all([courier, order])
        setup.flush()
        delivery = Delivery(
            order_id=order.id, courier_id=courier.id, status="delivered", fleet="odos",
            rider_pay_amount=14.5, delivered_at=datetime.now(UTC),
        )
        setup.add(delivery)
        setup.commit()
        ids = {"delivery": delivery.id, "order": order.id, "users": [buyer.id, rider.id],
               "courier": courier.id}

    results: list[bool] = []
    start = threading.Barrier(2)

    def settle():
        with Session(bind=engine) as session:
            start.wait(5)
            credited = credit_courier_for_delivery(session, session.get(Delivery, ids["delivery"]))
            session.commit()
            results.append(credited is not None)

    threads = [threading.Thread(target=settle) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    with Session(bind=engine) as check:
        try:
            credits = check.scalars(
                select(CourierWalletTransaction).where(
                    CourierWalletTransaction.delivery_id == ids["delivery"]
                )
            ).all()
            balance = check.scalar(
                select(CourierWallet.available_balance).where(
                    CourierWallet.courier_id == ids["courier"]
                )
            )
        finally:
            check.execute(delete(NotificationEvent).where(NotificationEvent.user_id.in_(ids["users"])))
            check.execute(delete(Order).where(Order.id == ids["order"]))
            check.execute(delete(User).where(User.id.in_(ids["users"])))
            check.commit()

    assert sorted(results) == [False, True], results
    assert len(credits) == 1 and balance == 14.5
