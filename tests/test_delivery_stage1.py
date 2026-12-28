"""Delivery stage 1: zones & rider pay, rider applications and invites, vendor
delivery modes, hybrid widening, the admin delivery desk and its permissions,
suspension, pool redaction, and late-alert recipients.

Runs against the real test database (rolled back per test), like the other
delivery tests.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.auth import get_current_user, get_optional_current_user
from app.core.config import settings
from app.core.database import get_db
from app.models import (
    Courier,
    CourierApplication,
    DeliveryEvent,
    DeliveryOffer,
    DeliveryZone,
    Order,
    OrderItem,
    Store,
    User,
    UserRole,
    VendorRiderInvite,
)
from tests.conftest import requires_db

pytestmark = requires_db

ACCRA = (5.6037, -0.1870)
# ~5 km north-east of the Accra centre point.
EAST_LEGON = (5.6400, -0.1550)
KUMASI = (6.6885, -1.6244)

DISPATCHER = {"dashboard.view", "delivery.view", "delivery.assign", "delivery.update_status", "orders.view"}
DELIVERY_MANAGER = {
    "dashboard.view", "delivery.view", "delivery.assign", "delivery.update_status",
    "delivery.manage_personnel", "delivery.view_proof", "delivery.export",
    "delivery.manage_settings", "orders.view",
}


# --------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def dispatch_on(monkeypatch):
    monkeypatch.setattr(settings, "courier_dispatch_enabled", True)


@pytest.fixture(autouse=True)
def clean_zones(db):
    """Zones are global; start each test from none so resolution is exact."""
    for zone in db.scalars(select(DeliveryZone)).all():
        zone.is_active = False
        zone.is_default = False
    db.flush()


@pytest.fixture
def client_as(db):
    from app.main import app

    def _client(user):
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_optional_current_user] = lambda: user
        return TestClient(app, raise_server_exceptions=True)

    yield _client
    for dep in (get_db, get_current_user, get_optional_current_user):
        app.dependency_overrides.pop(dep, None)


@pytest.fixture
def rbac_admin(db):
    from app.models.admin_rbac import AdminRole, AdminRolePermission, AdminUserRole
    from app.services.admin_rbac_seed import sync_permission_catalogue

    sync_permission_catalogue(db)

    def _make(codes: set[str]) -> User:
        user = User(
            full_name="Desk Admin",
            email=f"desk-{uuid.uuid4().hex[:10]}@example.com",
            role=UserRole.ADMIN,
            admin_permission="rbac",
        )
        db.add(user)
        role = AdminRole(
            slug=f"desk-{uuid.uuid4().hex[:10]}", name=f"Desk {uuid.uuid4().hex[:6]}",
            description="", is_system=False, is_active=True,
        )
        db.add(role)
        db.flush()
        for code in codes:
            db.add(AdminRolePermission(role_id=role.id, permission_code=code))
        db.add(AdminUserRole(user_id=user.id, role_id=role.id))
        db.flush()
        return user

    return _make


@pytest.fixture
def make_vendor(db):
    def _make(*, mode="own", lat=ACCRA[0], lng=ACCRA[1], fallback=10):
        user = User(
            full_name="Shop Owner",
            email=f"shop-{uuid.uuid4().hex[:10]}@example.com",
            role="vendor",
            vendor_status="approved",
        )
        db.add(user)
        db.flush()
        suffix = uuid.uuid4().hex[:10]
        store = Store(
            id=f"st_dl_{suffix}", slug=f"dl-{suffix}", title=f"Shop {suffix}",
            image_key="k.jpg", vendor_user_id=user.id, latitude=lat, longitude=lng,
            city="Accra", region="Greater Accra", address="1 Shop Lane",
            delivery_mode=mode, hybrid_fallback_minutes=fallback,
        )
        db.add(store)
        db.flush()
        return user, store

    return _make


@pytest.fixture
def make_paid_order(db, make_user):
    def _make(vendor_user: User, store: Store) -> Order:
        buyer = make_user()
        order = Order(
            order_number=f"ORD-{uuid.uuid4().hex[:10].upper()}",
            user_id=buyer.id,
            subtotal_amount=120.0,
            total_amount=120.0,
            address_full_name="Ama Buyer",
            address_phone="0201234567",
            address_street="7 Oxford Street",
            address_city="Accra",
            address_region="Greater Accra",
            payment_type="card",
            payment_label="Card",
            status="processing",
            payment_status="paid",
        )
        order.items.append(
            OrderItem(
                product_id=f"p_{uuid.uuid4().hex[:8]}", title="Thing", quantity=2,
                unit_price=60.0, line_total=120.0, vendor_user_id=vendor_user.id,
                store_id=store.id,
            )
        )
        db.add(order)
        db.flush()
        return order

    return _make


@pytest.fixture
def make_rider(db):
    def _make(*, vendor_id=None, online=True, status="active", name="Kofi Mensah", phone=None):
        user = User(
            full_name=name,
            email=f"rider-{uuid.uuid4().hex[:10]}@example.com",
            phone_number=phone or f"02{uuid.uuid4().int % 10**8:08d}",
            role="courier",
            courier_status="approved",
        )
        db.add(user)
        db.flush()
        courier = Courier(
            user_id=user.id, vendor_id=vendor_id, vehicle_type="motorbike",
            is_online=online, status=status,
        )
        db.add(courier)
        db.flush()
        return user, courier

    return _make


def _zone(db, *, center=ACCRA, radius=10, base=8, per_km=2, minimum=12, bonus=0,
          busy=False, default=False, name=None) -> DeliveryZone:
    zone = DeliveryZone(
        name=name or f"Zone {uuid.uuid4().hex[:6]}", city="Accra", region="Greater Accra",
        center_latitude=center[0], center_longitude=center[1], radius_km=radius,
        rider_base_pay=base, rider_per_km=per_km, rider_min_pay=minimum,
        busy_bonus=bonus, busy_active=busy, is_default=default, is_active=True,
    )
    db.add(zone)
    db.flush()
    return zone


def _offers(db, delivery) -> list[DeliveryOffer]:
    return list(
        db.scalars(
            select(DeliveryOffer)
            .where(DeliveryOffer.delivery_id == delivery.id)
            .order_by(DeliveryOffer.created_at.asc(), DeliveryOffer.status.desc())
        ).all()
    )


def _open_offer(db, delivery) -> DeliveryOffer | None:
    return db.scalar(
        select(DeliveryOffer).where(
            DeliveryOffer.delivery_id == delivery.id, DeliveryOffer.status == "open"
        )
    )


def _ready(db, order, vendor_user):
    from app.services.delivery_dispatch_service import active_delivery_for_order, offer_ready_order

    offer = offer_ready_order(db, order, actor=vendor_user)
    db.flush()
    return offer, active_delivery_for_order(db, order.id)


# --------------------------------------------------------------------------
# Zones & pay
# --------------------------------------------------------------------------


def test_haversine_and_road_factor():
    from app.services.delivery_zone_service import haversine_km, road_distance_km

    straight = haversine_km(*ACCRA, *EAST_LEGON)
    assert 5.0 < straight < 5.5
    road = road_distance_km(*ACCRA, *EAST_LEGON)
    assert float(road) == pytest.approx(round(straight * 1.3, 2), abs=0.011)
    assert road_distance_km(None, 1, 2, 3) is None


def test_zone_resolution_nearest_centre_then_default_then_none(db):
    from app.services.delivery_zone_service import resolve_zone

    assert resolve_zone(db, *ACCRA) is None
    big = _zone(db, center=ACCRA, radius=30, name="Greater Accra")
    near = _zone(db, center=EAST_LEGON, radius=10, name="East Legon")
    # Both contain East Legon; the nearer centre wins.
    assert resolve_zone(db, *EAST_LEGON).id == near.id
    assert resolve_zone(db, *ACCRA).id == big.id
    # Outside every circle: no default yet -> None; with a default -> default.
    assert resolve_zone(db, *KUMASI) is None
    fallback = _zone(db, center=(0, 0), radius=1, default=True, name="Fallback")
    assert resolve_zone(db, *KUMASI).id == fallback.id
    # No pickup pin at all also falls back to the default.
    assert resolve_zone(db, None, None).id == fallback.id
    # Inactive zones never match.
    near.is_active = False
    db.flush()
    assert resolve_zone(db, *EAST_LEGON).id == big.id


def test_pay_formula_minimum_and_busy_bonus(db):
    from decimal import Decimal

    from app.services.delivery_zone_service import compute_rider_pay

    zone = _zone(db, base=8, per_km=2.5, minimum=12)
    long_run = compute_rider_pay(zone, Decimal("6.20"))
    assert long_run.amount == Decimal("23.50")  # 8 + 2.5 x 6.2
    assert long_run.breakdown["distance"] == 15.5
    assert long_run.breakdown["minimum_top_up"] == 0

    short_run = compute_rider_pay(zone, Decimal("1.00"))
    assert short_run.amount == Decimal("12.00")  # max(12, 10.5)
    assert short_run.breakdown["minimum_top_up"] == 1.5

    zone.busy_bonus = 3
    zone.busy_active = True
    assert compute_rider_pay(zone, Decimal("1.00")).amount == Decimal("15.00")

    no_pin = compute_rider_pay(zone, None)
    assert no_pin.breakdown["distance_known"] is False
    assert no_pin.amount == Decimal("15.00")

    assert compute_rider_pay(None, Decimal("3")).amount is None


def test_pay_is_frozen_on_the_delivery(db, make_vendor, make_paid_order):
    from app.models.account import SavedAddress
    from app.services.delivery_dispatch_service import create_delivery_for_order

    vendor_user, store = make_vendor()
    zone = _zone(db, base=8, per_km=2, minimum=10)
    order = make_paid_order(vendor_user, store)
    db.add(
        SavedAddress(
            user_id=order.user_id, full_name="Ama", phone="0201234567",
            street=order.address_street, city=order.address_city, region=order.address_region,
            latitude=EAST_LEGON[0], longitude=EAST_LEGON[1],
        )
    )
    db.flush()

    delivery = create_delivery_for_order(db, order, actor=vendor_user)
    assert delivery.zone_id == zone.id
    assert delivery.dropoff_latitude == EAST_LEGON[0]
    assert 6 < delivery.distance_km < 7.5
    expected = round(8 + 2 * delivery.distance_km, 2)
    assert delivery.rider_pay_amount == pytest.approx(expected, abs=0.01)
    assert delivery.rider_pay_breakdown["zone"] == zone.name
    frozen = delivery.rider_pay_amount

    zone.rider_base_pay = 50
    zone.rider_per_km = 10
    db.flush()
    db.refresh(delivery)
    assert delivery.rider_pay_amount == frozen
    # Asking again returns the same live delivery, still at the frozen price.
    again = create_delivery_for_order(db, order, actor=vendor_user)
    assert again.id == delivery.id and again.rider_pay_amount == frozen


def test_no_zone_means_no_pay(db, make_vendor, make_paid_order):
    from app.services.delivery_dispatch_service import create_delivery_for_order

    vendor_user, store = make_vendor(lat=KUMASI[0], lng=KUMASI[1])
    _zone(db)  # Accra only
    delivery = create_delivery_for_order(db, make_paid_order(vendor_user, store), actor=vendor_user)
    assert delivery.zone_id is None
    assert delivery.rider_pay_amount is None


# --------------------------------------------------------------------------
# Vendor delivery mode
# --------------------------------------------------------------------------


def test_own_mode_is_unchanged(db, make_vendor, make_paid_order, make_rider):
    vendor_user, store = make_vendor(mode="own")
    _zone(db)
    make_rider(vendor_id=store.id)
    order = make_paid_order(vendor_user, store)
    offer, delivery = _ready(db, order, vendor_user)
    assert offer is None and delivery is None


def test_odos_mode_creates_delivery_and_pool_offer_once(db, make_vendor, make_paid_order, make_rider):
    vendor_user, store = make_vendor(mode="odos")
    _zone(db)
    make_rider(vendor_id=store.id)  # has own riders, but mode is odos
    order = make_paid_order(vendor_user, store)
    offer, delivery = _ready(db, order, vendor_user)
    assert offer is not None and offer.vendor_id is None
    assert delivery.status == "offered" and delivery.fleet == "odos"
    assert delivery.rider_pay_amount is not None
    # Idempotent: marking ready again never adds a second open offer.
    again, _ = _ready(db, order, vendor_user)
    assert again is None
    assert len([o for o in _offers(db, delivery) if o.status == "open"]) == 1


def test_odos_mode_respects_the_master_switch(db, make_vendor, make_paid_order, monkeypatch):
    vendor_user, store = make_vendor(mode="odos")
    _zone(db)
    monkeypatch.setattr(settings, "courier_dispatch_enabled", False)
    offer, delivery = _ready(db, make_paid_order(vendor_user, store), vendor_user)
    assert offer is None and delivery is None


def test_hybrid_offers_own_fleet_first_then_widens(db, make_vendor, make_paid_order, make_rider):
    from app.services.delivery_dispatch_service import widen_hybrid_offers

    vendor_user, store = make_vendor(mode="hybrid", fallback=5)
    _zone(db)
    make_rider(vendor_id=store.id)
    offer, delivery = _ready(db, make_paid_order(vendor_user, store), vendor_user)
    assert offer.vendor_id == store.id
    assert delivery.fleet == "vendor"

    db.refresh(offer)
    # Not yet past the fallback.
    assert widen_hybrid_offers(db, now=offer.created_at + timedelta(minutes=4)) == 0
    assert _open_offer(db, delivery).id == offer.id

    assert widen_hybrid_offers(db, now=offer.created_at + timedelta(minutes=6)) == 1
    db.refresh(offer)
    assert offer.status == "closed" and offer.closed_reason == "widened"
    pool = _open_offer(db, delivery)
    assert pool.id != offer.id and pool.vendor_id is None
    db.refresh(delivery)
    assert delivery.status == "offered" and delivery.fleet == "odos"
    assert db.scalar(
        select(DeliveryEvent.id).where(
            DeliveryEvent.delivery_id == delivery.id, DeliveryEvent.event == "widened_to_odos_pool"
        )
    )
    # Running again does nothing more.
    assert widen_hybrid_offers(db, now=offer.created_at + timedelta(minutes=30)) == 0


def test_hybrid_without_active_riders_goes_straight_to_pool(db, make_vendor, make_paid_order, make_rider):
    vendor_user, store = make_vendor(mode="hybrid")
    _zone(db)
    make_rider(vendor_id=store.id, status="suspended")
    offer, delivery = _ready(db, make_paid_order(vendor_user, store), vendor_user)
    assert offer.vendor_id is None and delivery.fleet == "odos"


def test_vendor_delivery_settings_mode_and_availability(db, client_as, make_vendor, make_rider):
    vendor_user, store = make_vendor(mode="own", lat=KUMASI[0], lng=KUMASI[1])
    make_rider(vendor_id=store.id)
    client = client_as(vendor_user)

    body = client.get("/api/vendor/delivery-settings").json()
    assert body["delivery_mode"] == "own"
    assert body["hybrid_fallback_minutes"] == 10
    assert body["odos_delivery_available"] is False
    assert body["active_rider_count"] == 1

    refused = client.patch("/api/vendor/delivery-settings", json={"delivery_mode": "odos"})
    assert refused.status_code == 422
    db.refresh(store)
    assert store.delivery_mode == "own"

    _zone(db, default=True, center=(0, 0), radius=1)
    ok = client.patch(
        "/api/vendor/delivery-settings",
        json={"delivery_mode": "hybrid", "hybrid_fallback_minutes": 7},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["delivery_mode"] == "hybrid"
    assert ok.json()["hybrid_fallback_minutes"] == 7
    assert ok.json()["odos_delivery_available"] is True
    db.refresh(store)
    assert store.odos_delivery_since is not None

    assert client.patch(
        "/api/vendor/delivery-settings", json={"hybrid_fallback_minutes": 1}
    ).status_code == 422


# --------------------------------------------------------------------------
# Rider applications & vendor invites
# --------------------------------------------------------------------------


def _application_body(phone="0241112233", **overrides):
    body = {
        "full_name": "Yaw Rider", "phone_number": phone, "vehicle_type": "motorbike",
        "plate_number": "GR 1234-24", "region": "Greater Accra", "city": "Accra",
        "licence_number": "DL-99", "licence_expires_at": "2028-01-31",
        "licence_document_url": "https://cdn.example.com/l.jpg",
    }
    body.update(overrides)
    return body


def test_apply_reject_reapply_approve(db, client_as, make_user, rbac_admin):
    applicant = make_user()
    rider_client = client_as(applicant)
    assert rider_client.get("/api/courier/application").status_code == 404

    created = rider_client.post("/api/courier/application", json=_application_body())
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["status"] == "pending" and body["vendor"] is None
    assert body["licence_expires_at"] == "2028-01-31"
    app_id = body["id"]

    manager = rbac_admin(DELIVERY_MANAGER)
    admin_client = client_as(manager)
    assert admin_client.post(
        f"/api/admin/delivery/applications/{app_id}/reject", json={"reason": ""}
    ).status_code == 422
    rejected = admin_client.post(
        f"/api/admin/delivery/applications/{app_id}/reject", json={"reason": "Licence photo unreadable"}
    )
    assert rejected.status_code == 200 and rejected.json()["status"] == "rejected"
    db.refresh(applicant)
    assert applicant.courier_status.value == "rejected"

    rider_client = client_as(applicant)
    again = rider_client.post("/api/courier/application", json=_application_body(plate_number="GR 9"))
    assert again.json()["id"] == app_id and again.json()["status"] == "pending"
    assert again.json()["rejection_reason"] is None

    listed = client_as(manager).get("/api/admin/delivery/applications").json()
    assert set(listed) == {"items", "has_more", "total"}
    assert any(item["id"] == app_id for item in listed["items"])

    approved = client_as(manager).post(f"/api/admin/delivery/applications/{app_id}/approve")
    assert approved.status_code == 200, approved.text
    detail = approved.json()
    assert detail["status"] == "approved" and detail["courier_id"]
    assert detail["documents_visible"] is True
    db.refresh(applicant)
    assert applicant.courier_status.value == "approved"
    courier = db.scalar(select(Courier).where(Courier.user_id == applicant.id))
    assert courier.vendor_id is None and courier.plate_number == "GR 9"
    assert client_as(manager).post(
        f"/api/admin/delivery/applications/{app_id}/approve"
    ).status_code == 409


def test_accepting_an_invite_with_a_verified_phone_joins_the_shops_fleet(db, client_as, make_vendor, make_user):
    vendor_user, store = make_vendor()
    vendor_client = client_as(vendor_user)
    invite = vendor_client.post(
        "/api/vendor/riders/invites", json={"full_name": "Esi Rider", "phone_number": "+233 24 555 6677"}
    )
    assert invite.status_code == 201, invite.text
    assert invite.json()["phone_number"] == "0245556677"
    assert invite.json()["status"] == "pending"

    applicant = make_user()
    applicant.phone_number = "0245556677"
    applicant.phone_verified = True
    db.flush()
    result = client_as(applicant).post(
        "/api/courier/application", json=_application_body(phone="0245556677")
    ).json()
    # Asked first: a shop typing in a number decides nothing for its owner.
    assert result["status"] == "pending" and result["vendor"] is None
    assert result["invited_by"] == {"id": store.id, "name": store.title}
    result = client_as(applicant).post("/api/courier/application/invite", json={"accept": True}).json()
    assert result["status"] == "approved" and result["invited_by"] is None
    assert result["vendor"] == {"id": store.id, "name": store.title}
    courier = db.scalar(select(Courier).where(Courier.user_id == applicant.id))
    assert courier.vendor_id == store.id
    row = db.get(VendorRiderInvite, uuid.UUID(invite.json()["id"]))
    assert row.status == "accepted" and row.accepted_user_id == applicant.id

    riders = client_as(vendor_user).get("/api/vendor/riders").json()
    assert [r["courier_id"] for r in riders["riders"]] == [str(courier.id)]
    assert riders["invites"] == []
    # An active rider with that number now blocks a fresh invite.
    assert client_as(vendor_user).post(
        "/api/vendor/riders/invites", json={"full_name": "Esi", "phone_number": "0245556677"}
    ).status_code == 409


def test_invite_match_with_unverified_phone_waits_for_review(db, client_as, make_vendor, make_user):
    vendor_user, store = make_vendor()
    client_as(vendor_user).post(
        "/api/vendor/riders/invites", json={"full_name": "Esi", "phone_number": "0249990000"}
    )
    applicant = make_user()
    result = client_as(applicant).post(
        "/api/courier/application", json=_application_body(phone="0249990000")
    ).json()
    result = client_as(applicant).post("/api/courier/application/invite", json={"accept": True}).json()
    assert result["status"] == "pending"
    assert result["vendor"]["id"] == store.id
    assert db.scalar(select(Courier).where(Courier.user_id == applicant.id)) is None


def test_duplicate_pending_invite_is_409_and_revoke(db, client_as, make_vendor):
    vendor_user, _store = make_vendor()
    client = client_as(vendor_user)
    first = client.post("/api/vendor/riders/invites", json={"full_name": "A", "phone_number": "0201110000"})
    assert first.status_code == 422  # name too short
    first = client.post("/api/vendor/riders/invites", json={"full_name": "Ab", "phone_number": "0201110000"})
    assert first.status_code == 201
    dup = client.post("/api/vendor/riders/invites", json={"full_name": "Ab", "phone_number": "233201110000"})
    assert dup.status_code == 409
    invite_id = first.json()["id"]
    assert client.delete(f"/api/vendor/riders/invites/{invite_id}").status_code == 204
    assert client.post(
        "/api/vendor/riders/invites", json={"full_name": "Ab", "phone_number": "0201110000"}
    ).status_code == 201


def test_vendor_remove_rider_suspends_not_reassigns(db, client_as, make_vendor, make_rider):
    vendor_user, store = make_vendor()
    _, courier = make_rider(vendor_id=store.id)
    _, other_store = make_vendor()
    _, stranger = make_rider(vendor_id=other_store.id)
    client = client_as(vendor_user)
    assert client.post(f"/api/vendor/riders/{stranger.id}/remove").status_code == 404
    assert client.post(f"/api/vendor/riders/{courier.id}/remove").status_code == 204
    db.refresh(courier)
    assert courier.status == "suspended" and courier.vendor_id == store.id
    assert courier.suspended_reason == "Removed by vendor" and courier.is_online is False


# --------------------------------------------------------------------------
# Suspension, pool redaction and scope
# --------------------------------------------------------------------------


def test_suspended_courier_cannot_go_online_see_pool_claim_or_be_assigned(
    db, make_vendor, make_paid_order, make_rider, rbac_admin
):
    from app.controllers.courier_controller import (
        claim_delivery_offer,
        list_delivery_pool,
        update_courier_status,
    )
    from app.schemas.courier import CourierStatusUpdate
    from app.services.delivery_admin_actions import assign_delivery

    vendor_user, store = make_vendor(mode="odos")
    _zone(db)
    offer, delivery = _ready(db, make_paid_order(vendor_user, store), vendor_user)
    rider_user, courier = make_rider()
    courier.status = "suspended"
    courier.suspended_reason = "Late returns"
    db.flush()

    for call in (
        lambda: update_courier_status(db, rider_user, CourierStatusUpdate(is_online=True)),
        lambda: list_delivery_pool(db, rider_user),
        lambda: claim_delivery_offer(db, rider_user, offer.id),
    ):
        with pytest.raises(HTTPException) as exc:
            call()
        assert exc.value.status_code == 403
        assert "Late returns" in exc.value.detail
    # Going offline is always allowed.
    update_courier_status(db, rider_user, CourierStatusUpdate(is_online=False))

    with pytest.raises(HTTPException) as exc:
        assign_delivery(db, rbac_admin(DISPATCHER), delivery.id, courier.id, None)
    assert exc.value.status_code == 409


def test_admin_suspend_forces_offline_and_reinstate(db, client_as, make_rider, rbac_admin):
    _, courier = make_rider(online=True)
    manager = client_as(rbac_admin(DELIVERY_MANAGER))
    res = manager.post(f"/api/admin/delivery/riders/{courier.id}/suspend", json={"reason": "Fraud check"})
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "suspended" and res.json()["is_online"] is False
    assert res.json()["suspended_reason"] == "Fraud check"
    back = manager.post(f"/api/admin/delivery/riders/{courier.id}/reinstate")
    assert back.json()["status"] == "active"


def test_pool_is_redacted_and_scoped(db, make_vendor, make_paid_order, make_rider):
    from app.controllers.courier_controller import list_delivery_pool

    vendor_user, store = make_vendor(mode="odos")
    _zone(db)
    pool_offer, pool_delivery = _ready(db, make_paid_order(vendor_user, store), vendor_user)

    hybrid_user, hybrid_store = make_vendor(mode="hybrid")
    hybrid_rider_user, _ = make_rider(vendor_id=hybrid_store.id)
    scoped_offer, _ = _ready(db, make_paid_order(hybrid_user, hybrid_store), hybrid_user)
    assert scoped_offer.vendor_id == hybrid_store.id

    odos_rider_user, _ = make_rider()
    seen = {o.id: o for o in list_delivery_pool(db, odos_rider_user)}
    assert pool_offer.id in seen and scoped_offer.id not in seen  # H3
    item = seen[pool_offer.id].model_dump()
    assert item["dropoff_area"] == "Accra, Greater Accra"
    assert item["rider_pay_amount"] == pool_delivery.rider_pay_amount
    assert item["pickup_name"] == store.title
    for leaked in ("subtotal_amount", "total_amount", "dropoff_address", "customer_name",
                   "address_street", "dropoff_latitude"):
        assert leaked not in item  # H1, H2
    # The shop's pin is public and drives the rider's Home map; the customer's never is.
    assert (item["pickup_latitude"], item["pickup_longitude"]) == (store.latitude, store.longitude)
    assert "dropoff_longitude" not in item

    vendor_seen = {o.id for o in list_delivery_pool(db, hybrid_rider_user)}
    assert scoped_offer.id in vendor_seen and pool_offer.id not in vendor_seen


def test_claim_sets_fleet_from_courier(db, make_vendor, make_paid_order, make_rider):
    from app.controllers.courier_controller import claim_delivery_offer

    vendor_user, store = make_vendor(mode="hybrid")
    _zone(db)
    rider_user, courier = make_rider(vendor_id=store.id)
    offer, delivery = _ready(db, make_paid_order(vendor_user, store), vendor_user)
    result = claim_delivery_offer(db, rider_user, offer.id)
    assert result.fleet == "vendor" and result.rider_pay_amount == delivery.rider_pay_amount


# --------------------------------------------------------------------------
# Admin desk: assign / unassign / cancel and fleet rules
# --------------------------------------------------------------------------


def test_assign_unassign_cancel_rules(db, client_as, make_vendor, make_paid_order, make_rider, rbac_admin):
    vendor_user, store = make_vendor(mode="odos")
    _zone(db)
    offer, delivery = _ready(db, make_paid_order(vendor_user, store), vendor_user)
    _, other_store = make_vendor()
    _, other_vendors_rider = make_rider(vendor_id=other_store.id)
    _, odos_rider = make_rider()
    _, busy_rider = make_rider()

    dispatcher = client_as(rbac_admin(DISPATCHER))
    url = f"/api/admin/delivery/deliveries/{delivery.id}"

    detail = dispatcher.get(url).json()
    assert detail["allowed_actions"] == ["assign", "cancel"]
    assert detail["customer_details_visible"] is False and detail["dropoff_address"] is None
    assert detail["offers"][0]["status"] == "open"

    wrong_fleet = dispatcher.post(f"{url}/assign", json={"courier_id": str(other_vendors_rider.id)})
    assert wrong_fleet.status_code == 409

    assigned = dispatcher.post(f"{url}/assign", json={"courier_id": str(odos_rider.id), "note": "nearest"})
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    assert body["status"] == "accepted" and body["rider"]["courier_id"] == str(odos_rider.id)
    assert body["fleet"] == "odos"
    # Stage 2 adds the pickup-code reset while a rider is collecting.
    assert body["allowed_actions"] == ["unassign", "cancel", "reset_pickup_code"]
    assert any(e["kind"] == "assign" and e["note"] == "nearest" for e in body["events"])
    db.refresh(offer)
    assert offer.status == "closed" and offer.closed_reason == "admin_assigned"
    assert _open_offer(db, delivery) is None

    # Already held: assigning again is refused until unassigned.
    assert dispatcher.post(f"{url}/assign", json={"courier_id": str(busy_rider.id)}).status_code == 409

    unassigned = dispatcher.post(f"{url}/unassign", json={"reason": "Rider phone off"})
    assert unassigned.status_code == 200
    assert unassigned.json()["status"] == "offered" and unassigned.json()["rider"] is None
    assert _open_offer(db, delivery) is not None

    # Not after pickup.
    dispatcher.post(f"{url}/assign", json={"courier_id": str(odos_rider.id)})
    db.refresh(delivery)
    delivery.status = "picked_up"
    db.flush()
    assert dispatcher.post(f"{url}/unassign", json={"reason": "x" * 5}).status_code == 409
    assert dispatcher.post(f"{url}/cancel", json={"reason": "Shop closed"}).status_code == 409
    delivery.status = "accepted"
    db.flush()
    cancelled = dispatcher.post(f"{url}/cancel", json={"reason": "Shop closed"})
    assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["allowed_actions"] == []

    from app.models import SystemEventLog

    actions = set(
        db.scalars(
            select(SystemEventLog.action).where(SystemEventLog.entity_id == str(delivery.id))
        ).all()
    )
    assert {"delivery.assign", "delivery.unassign", "delivery.cancel"} <= actions


def test_vendor_rider_can_take_own_vendors_delivery(db, make_vendor, make_paid_order, make_rider, rbac_admin):
    from app.services.delivery_admin_actions import assign_delivery

    vendor_user, store = make_vendor(mode="odos")
    _zone(db)
    _, delivery = _ready(db, make_paid_order(vendor_user, store), vendor_user)
    _, own_rider = make_rider(vendor_id=store.id)
    assigned = assign_delivery(db, rbac_admin(DISPATCHER), delivery.id, own_rider.id, None)
    assert assigned.fleet == "vendor" and assigned.courier_id == own_rider.id


def test_admin_lists_and_overview(db, client_as, make_vendor, make_paid_order, make_rider, rbac_admin):
    vendor_user, store = make_vendor(mode="odos")
    _zone(db)
    _, delivery = _ready(db, make_paid_order(vendor_user, store), vendor_user)
    make_rider(online=True)
    client = client_as(rbac_admin(DISPATCHER))

    overview = client.get("/api/admin/delivery/overview").json()
    assert overview["awaiting_rider"] >= 1
    assert set(overview["riders_online"]) == {"odos", "vendor"}

    page = client.get(
        "/api/admin/delivery/deliveries", params={"status": "awaiting", "vendor_id": store.id}
    ).json()
    assert page["total"] == 1 and page["has_more"] is False
    item = page["items"][0]
    assert item["id"] == str(delivery.id) and item["store"]["id"] == store.id
    assert isinstance(item["rider_pay_amount"], int | float)
    assert client.get("/api/admin/delivery/deliveries", params={"status": "bogus"}).status_code == 422
    assert client.get(
        "/api/admin/delivery/deliveries", params={"status": "delivered", "vendor_id": store.id}
    ).json()["total"] == 0

    riders = client.get("/api/admin/delivery/riders", params={"fleet": "odos", "limit": 5}).json()
    assert set(riders) == {"items", "has_more", "total"}
    vendors = client.get("/api/admin/delivery/vendors", params={"mode": "odos", "q": store.title}).json()
    assert vendors["items"][0]["store_id"] == store.id
    assert vendors["items"][0]["deliveries_30d"] == 1


# --------------------------------------------------------------------------
# Permissions
# --------------------------------------------------------------------------


def test_dispatcher_cannot_edit_zones_modes_or_riders(db, client_as, make_vendor, make_user, rbac_admin):
    dispatcher = client_as(rbac_admin(DISPATCHER))
    zone_body = {
        "name": "Osu", "center_latitude": ACCRA[0], "center_longitude": ACCRA[1],
        "radius_km": 4, "rider_base_pay": "8.00", "rider_per_km": 2, "rider_min_pay": 10,
    }
    assert dispatcher.get("/api/admin/delivery/zones").status_code == 200
    assert dispatcher.post("/api/admin/delivery/zones", json=zone_body).status_code == 403
    _, store = make_vendor()
    assert dispatcher.patch(
        f"/api/admin/delivery/vendors/{store.id}", json={"delivery_mode": "odos"}
    ).status_code == 403
    application = CourierApplication(
        user_id=make_user().id, full_name="X Y", phone_number="0200000001",
        vehicle_type="bike", region="GA", city="Accra",
    )
    db.add(application)
    db.flush()
    assert dispatcher.post(
        f"/api/admin/delivery/applications/{application.id}/approve"
    ).status_code == 403
    # Document links are hidden from a desk that can't manage personnel.
    detail = dispatcher.get(f"/api/admin/delivery/applications/{application.id}").json()
    assert detail["documents_visible"] is False

    outsider = client_as(rbac_admin({"dashboard.view", "orders.view"}))
    assert outsider.get("/api/admin/delivery/overview").status_code == 403
    shopper = client_as(make_user())
    assert shopper.get("/api/admin/delivery/overview").status_code == 403


def test_zone_crud_default_and_quote(db, client_as, rbac_admin):
    manager = client_as(rbac_admin(DELIVERY_MANAGER))
    body = {
        "name": "Osu", "city": "Accra", "center_latitude": ACCRA[0], "center_longitude": ACCRA[1],
        "radius_km": 10, "rider_base_pay": "8.00", "rider_per_km": 2.5, "rider_min_pay": 12,
        "busy_bonus": 3, "busy_active": False, "is_default": True,
    }
    assert manager.post("/api/admin/delivery/zones", json={**body, "rider_base_pay": "8.001"}).status_code == 422
    assert manager.post("/api/admin/delivery/zones", json={**body, "rider_per_km": -1}).status_code == 422
    first = manager.post("/api/admin/delivery/zones", json=body)
    assert first.status_code == 201, first.text
    zone = first.json()
    assert zone["rider_base_pay"] == 8 and zone["rider_per_km"] == 2.5 and zone["is_default"]
    second = manager.post("/api/admin/delivery/zones", json={**body, "name": "Spare"}).json()
    # Only one active default at a time.
    zones = {z["id"]: z for z in manager.get("/api/admin/delivery/zones").json()}
    assert zones[second["id"]]["is_default"] is True
    assert zones[zone["id"]]["is_default"] is False

    patched = manager.patch(
        f"/api/admin/delivery/zones/{zone['id']}", json={"busy_active": True, "rider_min_pay": 0}
    )
    assert patched.status_code == 200 and patched.json()["busy_active"] is True
    assert manager.patch(f"/api/admin/delivery/zones/{zone['id']}", json={"name": None}).status_code == 422

    quote = manager.post(
        "/api/admin/delivery/zones/quote",
        json={"pickup_latitude": ACCRA[0], "pickup_longitude": ACCRA[1],
              "dropoff_latitude": EAST_LEGON[0], "dropoff_longitude": EAST_LEGON[1]},
    ).json()
    assert quote["zone"]["id"] in {zone["id"], second["id"]}
    assert quote["distance_km"] > 6
    assert quote["rider_pay_breakdown"]["distance_km"] == quote["distance_km"]

    gone = manager.delete(f"/api/admin/delivery/zones/{zone['id']}")
    assert gone.status_code == 200 and gone.json()["is_active"] is False
    assert db.get(DeliveryZone, uuid.UUID(zone["id"])) is not None


def test_admin_sets_vendor_mode_and_it_is_audited(db, client_as, make_vendor, rbac_admin):
    from app.models import SystemEventLog

    _, store = make_vendor()
    _zone(db)
    manager = client_as(rbac_admin(DELIVERY_MANAGER))
    res = manager.patch(f"/api/admin/delivery/vendors/{store.id}", json={"delivery_mode": "odos"})
    assert res.status_code == 200, res.text
    assert res.json()["delivery_mode"] == "odos" and res.json()["odos_delivery_since"]
    assert db.scalar(
        select(SystemEventLog.id).where(
            SystemEventLog.entity_id == store.id,
            SystemEventLog.action == "delivery.vendor_mode_update",
        )
    )


# --------------------------------------------------------------------------
# Late-delivery alert recipients
# --------------------------------------------------------------------------


def test_sla_alerts_go_only_to_admins_who_can_see_deliveries(db, rbac_admin):
    from app.services.admin_rbac import SUPER_ADMIN_FLAG
    from app.services.delivery_ops_monitor_service import _admin_users

    def legacy(band):
        user = User(
            full_name=f"Legacy {band}", email=f"legacy-{uuid.uuid4().hex[:10]}@example.com",
            role=UserRole.ADMIN, admin_permission=band,
        )
        db.add(user)
        db.flush()
        return user

    super_admin = legacy(SUPER_ADMIN_FLAG)
    band_admin = legacy("admin")
    analyst = legacy("analyst")
    with_view = rbac_admin({"dashboard.view", "delivery.view"})
    without = rbac_admin({"dashboard.view", "orders.view"})

    recipients = {u.id for u in _admin_users(db)}
    assert {super_admin.id, band_admin.id, with_view.id} <= recipients
    assert analyst.id not in recipients and without.id not in recipients


# --------------------------------------------------------------------------
# Seller order: who is delivering
# --------------------------------------------------------------------------


def test_vendor_order_shows_the_delivery(db, make_vendor, make_paid_order, make_rider):
    from app.controllers.courier_controller import claim_delivery_offer
    from app.controllers.vendor_controller import get_vendor_order, list_vendor_orders_payloads

    vendor_user, store = make_vendor(mode="odos")
    _zone(db)
    order = make_paid_order(vendor_user, store)
    assert get_vendor_order(db, vendor_user, str(order.id)).delivery is None

    offer, delivery = _ready(db, order, vendor_user)
    waiting = get_vendor_order(db, vendor_user, str(order.id)).delivery
    assert waiting.status == "offered" and waiting.rider_name is None and waiting.fleet == "odos"

    rider_user, _ = make_rider(name="Kwame Ofori Boateng", phone="0277000111")
    claim_delivery_offer(db, rider_user, offer.id)
    held = get_vendor_order(db, vendor_user, str(order.id)).delivery
    assert held.rider_name == "Kwame B."
    assert held.rider_phone == "0277000111"
    assert held.vehicle_type == "motorbike" and held.accepted_at is not None

    listed = {o.id: o for o in list_vendor_orders_payloads(db, vendor_user, include_unfulfillable=True)}
    assert listed[order.id].delivery.id == delivery.id

    db.refresh(delivery)
    delivery.status = "delivered"
    delivery.delivered_at = datetime.now(UTC)
    db.flush()
    done = get_vendor_order(db, vendor_user, str(order.id)).delivery
    assert done.rider_name == "Kwame B." and done.rider_phone is None
