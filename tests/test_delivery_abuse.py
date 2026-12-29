"""Ways to take money or parcels that aren't yours. Each of these worked, or
nearly did, before it was closed."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.models import (
    Courier,
    CourierApplication,
    CourierWallet,
    Delivery,
    DeliveryEvent,
    Order,
    OrderItem,
    OrderPackage,
    OrderRefund,
    Product,
    User,
)
from tests.conftest import requires_db
from tests.test_delivery_live import (  # noqa: F401  (fixtures)
    HOME,
    SHOP,
    _confirm_return,
    _go,
    _missed,
    _ping,
    _shopper,
    _told,
    _wallet,
    live,
)
from tests.test_delivery_stage1 import (  # noqa: F401  (fixtures)
    ACCRA,
    DISPATCHER,
    _application_body,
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
from tests.test_delivery_stage2 import (  # noqa: F401  (fixtures)
    _dropoff_code,
    _verify_dropoff,
    _verify_pickup,
    run,
)

pytestmark = requires_db

MANAGER = {"dashboard.view", "delivery.view", "delivery.assign", "delivery.manage_personnel"}


@pytest.fixture
def two_shops(db, make_vendor, make_user):
    """A paid order from two shops, 70 + 60 with delivery 9 + 10."""

    def _make():
        shopper = make_user()
        order = Order(
            order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=shopper.id, subtotal_amount=130,
            shipping_amount=19, total_amount=149, address_full_name="T", address_phone="0200000000",
            address_street="1 St", address_city="Accra", address_region="Greater Accra", payment_type="card",
            payment_label="Card", status="processing", payment_status="paid", vendor_status="confirmed",
            inventory_state="reserved",
        )
        shops = []
        for number, (price, fee) in enumerate(((70.0, 9.0), (60.0, 10.0)), start=1):
            owner, store = make_vendor()
            product = Product(id=f"p-{uuid.uuid4().hex[:10]}", title="Thing", price=price, image_key="k",
                              stock=5, status="active", is_active=True, vendor_user_id=owner.id)
            db.add(product)
            order.items.append(OrderItem(product_id=product.id, title="Thing", quantity=1, unit_price=price,
                                         line_total=price, vendor_user_id=owner.id, store_id=store.id))
            order.packages.append(OrderPackage(vendor_user_id=owner.id, store_id=store.id, package_number=number,
                                               vendor_status="confirmed", items_subtotal=price, delivery_fee=fee))
            shops.append((owner, product))
        db.add(order)
        db.flush()
        return shopper, order, shops

    return _make


def _refunded(db, order) -> float:
    return float(db.scalar(select(func.coalesce(func.sum(OrderRefund.amount), 0)).where(
        OrderRefund.order_id == order.id)))


def _ask_to_cancel(client_as, shopper, order):
    return client_as(shopper).post(
        f"/api/orders/{order.id}/cancellation-request", json={"reason_code": "changed_my_mind"}
    )


# --- refunds ---------------------------------------------------------------


@pytest.mark.parametrize("stage", ["out_for_delivery", "delivered"])
def test_an_order_half_sent_cannot_be_cancelled_whole(db, two_shops, client_as, stage):
    shopper, order, _ = two_shops()
    order.packages[0].vendor_status = order.packages[0].delivery_status = stage
    db.flush()
    assert _ask_to_cancel(client_as, shopper, order).status_code == 409
    assert _refunded(db, order) == 0


def test_a_shop_accepting_a_cancellation_answers_for_itself_only(db, two_shops):
    from app.controllers.order_cancellation_controller import decide_cancellation

    _, order, ((first, product), (_, other)) = two_shops()
    order.cancellation_status = "requested"
    db.flush()
    decide_cancellation(db, first, order.id, approve=True)
    db.refresh(order)
    assert [p.vendor_status for p in order.packages] == ["cancelled", "confirmed"]
    assert order.status != "cancelled" and _refunded(db, order) == 79
    db.refresh(product)
    db.refresh(other)
    assert (product.stock, other.stock) == (6, 5)


@pytest.mark.parametrize("stage", ["out_for_delivery", "delivered"])
def test_an_old_cancellation_request_cannot_be_approved_once_sent(db, live, client_as, stage):
    from fastapi import HTTPException

    from app.controllers.order_cancellation_controller import decide_cancellation

    live.package.vendor_status = stage
    live.order.cancellation_status = "requested"
    db.flush()
    with pytest.raises(HTTPException) as refused:
        decide_cancellation(db, live.vendor_user, live.order.id, approve=True)
    assert refused.value.status_code == 409
    assert _refunded(db, live.order) == 0
    decide_cancellation(db, live.vendor_user, live.order.id, approve=False)


def test_nothing_is_collected_while_a_cancellation_waits(db, live, client_as):
    from fastapi import HTTPException

    live.order.cancellation_status = "requested"
    db.flush()
    with pytest.raises(HTTPException) as refused:
        _verify_pickup(db, live)
    assert refused.value.status_code == 409


def test_cancelling_a_package_twice_refunds_once(db, two_shops, client_as):
    from fastapi import HTTPException

    from app.controllers.order_cancellation_controller import cancel_vendor_package

    _, order, ((first, product), _) = two_shops()
    shop = client_as(first)
    url = f"/api/vendor/orders/{order.id}/status"
    assert shop.patch(url, json={"status": "cancelled"}).status_code == 200
    db.scalar(select(OrderRefund).where(OrderRefund.order_id == order.id)).status = "successful"
    db.flush()
    assert shop.patch(url, json={"status": "cancelled"}).status_code == 200
    with pytest.raises(HTTPException):
        cancel_vendor_package(db, first, order.id, first.id, reason_code="other")
    db.refresh(product)
    assert _refunded(db, order) == 79 and product.stock == 6


def test_one_shop_then_the_rest_never_refunds_more_than_was_paid(db, two_shops, client_as):
    _, order, ((first, _), (second, _)) = two_shops()
    for owner in (first, second):
        assert client_as(owner).patch(
            f"/api/vendor/orders/{order.id}/status", json={"status": "cancelled"}
        ).status_code == 200
    assert _refunded(db, order) == order.total_amount


# --- pay -------------------------------------------------------------------


def test_a_pin_in_another_country_does_not_set_the_pay(db, make_vendor, make_paid_order):
    _zone(db, base=8, per_km=2, minimum=12)
    vendor_user, store = make_vendor(mode="odos")
    order = make_paid_order(vendor_user, store)
    order.address_latitude, order.address_longitude = 51.5, 0.0
    _, delivery = _ready(db, order, vendor_user)
    assert delivery.rider_pay_amount == 8 + 2 * 40
    assert delivery.rider_pay_breakdown["distance_capped"] is True


def test_a_trip_nobody_saw_waits_for_a_person(db, live, client_as, rbac_admin):
    live.delivery.rider_pay_amount = 15
    db.flush()
    _verify_pickup(db, live)
    rider = client_as(live.rider_user)
    _ping(rider, SHOP)  # never left
    _go(rider, live, "arrive-at-customer")
    body = _go(rider, live, "fail-delivery", reason="customer_unavailable")
    assert body["failed_trip_pay_checked"] is True
    _confirm_return(live, client_as)
    assert _wallet(db, live.courier) == 0

    url = f"/api/admin/delivery/deliveries/{live.delivery.id}"
    assert client_as(rbac_admin(DISPATCHER)).post(f"{url}/trip-pay", json={"pay": True}).status_code == 403
    desk = client_as(rbac_admin(MANAGER))
    detail = desk.get(url).json()
    assert "review_trip_pay" in detail["allowed_actions"]
    assert detail["settlement"]["arrival_distance_m"] > 1000 and detail["settlement"]["failed_trip_amount"] == 7.5
    assert desk.post(f"{url}/trip-pay", json={"pay": True}).status_code == 200
    assert _wallet(db, live.courier) == 7.5
    assert desk.post(f"{url}/trip-pay", json={"pay": True}).status_code == 409


def test_a_second_failed_trip_on_one_order_waits_too(db, live, client_as, make_rider):
    live.delivery.rider_pay_amount = 15
    db.flush()
    _missed(db, live, client_as)
    assert _wallet(db, live.courier) == 7.5
    client_as(live.vendor_user).post(f"/api/vendor/orders/{live.order.id}/request-courier")
    again = db.scalar(select(Delivery).where(Delivery.order_id == live.order.id, Delivery.id != live.delivery.id))
    from app.models import DeliveryOffer

    offer = db.scalar(select(DeliveryOffer).where(DeliveryOffer.delivery_id == again.id))
    assert client_as(live.rider_user).post(f"/api/courier/pool/{offer.id}/claim").status_code == 200
    again.created_at = datetime.now(UTC)
    again.dropoff_latitude, again.dropoff_longitude, again.rider_pay_amount = *HOME, 15
    db.flush()
    live.delivery = again
    _missed(db, live, client_as)
    assert _wallet(db, live.courier) == 7.5 and again.failed_trip_review == "pending"


def test_silence_does_not_pay_while_an_odos_rider_has_the_parcel(db, live, make_user, client_as, rbac_admin):
    from app.services.delivery_lifecycle_service import auto_release_package
    from app.services.delivery_watch_service import watch_deliveries

    boss = rbac_admin(MANAGER)
    _verify_pickup(db, live)
    live.package.auto_release_at = datetime.now(UTC) - timedelta(minutes=1)
    db.flush()
    auto_release_package(db, live.order.id, live.package.id)
    db.refresh(live.package)
    assert live.package.delivery_status == "out_for_delivery" and _wallet(db, live.courier) == 0
    for _ in range(2):
        watch_deliveries(db, now=datetime.now(UTC) + timedelta(hours=4))
    assert len(_told(db, boss.id, kind="delivery_overdue")) == 1


def test_a_lost_parcel_refunds_the_shopper_and_pays_nobody(db, live, client_as, rbac_admin):
    live.package.delivery_fee = live.order.shipping_amount = 15
    live.order.total_amount = 135
    _verify_pickup(db, live)
    code = _dropoff_code(db, live.delivery)
    url = f"/api/admin/delivery/deliveries/{live.delivery.id}/report-lost"
    assert client_as(rbac_admin(DISPATCHER)).post(url, json={"reason": "Phone off"}).status_code == 403
    done = client_as(rbac_admin(MANAGER)).post(url, json={"reason": "Phone off for two days"})
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "disputed"
    db.refresh(live.order)
    db.refresh(live.courier)
    assert live.order.status == "cancelled" and _refunded(db, live.order) == 135
    assert live.courier.status == "suspended" and _wallet(db, live.courier) == 0
    assert client_as(live.rider_user).post(
        f"/api/courier/deliveries/{live.delivery.id}/verify-dropoff", json={"code": code}
    ).status_code == 409
    assert client_as(_shopper(db, live)).post(f"/api/orders/{live.order.id}/confirm-received").status_code >= 400


def test_nobody_pays_out_to_themselves(db, live, rbac_admin):
    from fastapi import HTTPException

    from app.models import CourierWithdrawalRequest
    from app.services.courier_wallet_service import admin_approve, admin_mark_paid
    from app.services.delivery_settlement_service import lock_courier_wallet

    wallet = lock_courier_wallet(db, live.courier.id)
    request = CourierWithdrawalRequest(
        wallet_id=wallet.id, courier_id=live.courier.id, amount=20, status="pending",
        payout_method_type="mobile_money", payout_account_name="K", payout_account_number="0240000000",
    )
    db.add(request)
    db.flush()
    for attempt in (lambda: admin_approve(db, live.rider_user, request.id),
                    lambda: admin_mark_paid(db, live.rider_user, request.id, "ref-1")):
        with pytest.raises(HTTPException) as refused:
            attempt()
        assert refused.value.status_code == 403


# --- riders ----------------------------------------------------------------


def test_wrong_codes_add_up_across_visits(db, live, client_as, monkeypatch, rbac_admin):
    import app.services.delivery_handover_service as handover

    monkeypatch.setattr(handover, "limit_verification", lambda *_: None)
    _verify_pickup(db, live)
    rider = client_as(live.rider_user)

    def guess():
        right = _dropoff_code(db, live.delivery)
        return rider.post(
            f"/api/courier/deliveries/{live.delivery.id}/verify-dropoff",
            json={"code": "0000" if right != "0000" else "1111"},
        ).json()

    for _ in range(4):
        guess()
    _go(rider, live, "arrive-at-customer")
    _go(rider, live, "report-customer-unavailable", reason="customer_unavailable")
    _go(rider, live, "start-dropoff")
    assert guess()["locked"] is True
    _go(rider, live, "arrive-at-customer")
    _go(rider, live, "report-customer-unavailable", reason="customer_unavailable")
    again = rider.post(f"/api/courier/deliveries/{live.delivery.id}/start-dropoff")
    assert again.status_code == 409 and "locked" in again.json()["detail"]


def test_three_visits_then_back_to_the_shop(db, live, client_as):
    _verify_pickup(db, live)
    rider = client_as(live.rider_user)
    for visit in range(3):
        if visit:
            _go(rider, live, "start-dropoff")
        _go(rider, live, "arrive-at-customer")
        _go(rider, live, "report-customer-unavailable", reason="customer_unavailable")
    assert rider.post(f"/api/courier/deliveries/{live.delivery.id}/start-dropoff").status_code == 409
    _go(rider, live, "fail-delivery", reason="customer_unavailable")


@pytest.mark.parametrize("who", ["shopper", "shop"])
def test_nobody_delivers_to_themselves(db, make_vendor, make_paid_order, make_rider, client_as, rbac_admin, who):
    vendor_user, store = make_vendor(mode="odos")
    order = make_paid_order(vendor_user, store)
    rider, courier = make_rider()
    if who == "shopper":
        order.user_id = rider.id
    else:
        store.vendor_user_id = rider.id
    db.flush()
    offer, delivery = _ready(db, order, vendor_user)
    client = client_as(rider)
    assert client.get("/api/courier/pool").json() == []
    assert client.post(f"/api/courier/pool/{offer.id}/claim").status_code == 403
    assert client_as(rbac_admin(DISPATCHER)).post(
        f"/api/admin/delivery/deliveries/{delivery.id}/assign", json={"courier_id": str(courier.id)}
    ).status_code == 409


def test_an_administrator_is_not_a_rider(db, rbac_admin, client_as):
    admin = client_as(rbac_admin(DISPATCHER))
    assert admin.post("/api/courier/profile", json={"vehicle_type": "car"}).status_code == 403
    assert admin.get("/api/courier/pool").status_code == 403


def test_turned_down_or_handed_back_means_gone(db, live, client_as):
    rider = client_as(live.rider_user)
    _go(rider, live, "release", reason="too_far")
    from app.models import DeliveryOffer

    offer = db.scalar(select(DeliveryOffer).where(
        DeliveryOffer.delivery_id == live.delivery.id, DeliveryOffer.status == "open"))
    assert rider.post(f"/api/courier/pool/{offer.id}/claim").status_code == 409


def test_a_rider_who_never_comes_is_warned_then_replaced(db, live):
    from app.services.delivery_watch_service import watch_deliveries

    accepted = live.delivery.accepted_at
    watch_deliveries(db, now=accepted + timedelta(minutes=26))
    watch_deliveries(db, now=accepted + timedelta(minutes=30))
    assert len(_told(db, live.rider_user.id, kind="courier_late_pickup")) == 1
    db.refresh(live.delivery)
    assert live.delivery.courier_id == live.courier.id
    watch_deliveries(db, now=accepted + timedelta(minutes=46))
    db.refresh(live.delivery)
    assert live.delivery.courier_id is None and live.delivery.status == "offered"


def test_a_shop_cannot_call_a_rider_for_what_already_left(db, make_vendor, make_paid_order, client_as):
    from app.services.order_package_service import ensure_packages

    vendor_user, store = make_vendor(mode="own")
    order = make_paid_order(vendor_user, store)
    [package] = ensure_packages(db, order)
    package.vendor_status = package.delivery_status = "out_for_delivery"
    db.flush()
    assert client_as(vendor_user).post(f"/api/vendor/orders/{order.id}/request-courier").status_code == 409


def test_a_two_shop_order_never_sends_a_rider_to_the_wrong_shop(db, two_shops, client_as):
    _, order, (_, (second, _)) = two_shops()
    asked = client_as(second).post(f"/api/vendor/orders/{order.id}/request-courier")
    assert asked.status_code == 200
    assert order.packages[1].store_id == db.get(Delivery, uuid.UUID(asked.json()["delivery_id"])).vendor_id


def test_a_rider_turns_a_shops_invite_down(db, client_as, make_vendor, make_user, rbac_admin):
    vendor_user, _ = make_vendor()
    client_as(vendor_user).post(
        "/api/vendor/riders/invites", json={"full_name": "Esi", "phone_number": "0245556688"})
    applicant = make_user()
    applicant.phone_number, applicant.phone_verified = "0245556688", True
    db.flush()
    client_as(applicant).post("/api/courier/application", json=_application_body(phone="0245556688"))
    answer = client_as(applicant).post("/api/courier/application/invite", json={"accept": False}).json()
    assert answer["status"] == "pending" and answer["invited_by"] is None and answer["vendor"] is None
    assert client_as(rbac_admin(MANAGER)).post(
        f"/api/admin/delivery/applications/{answer['id']}/approve").status_code == 200
    assert db.scalar(select(Courier).where(Courier.user_id == applicant.id)).vendor_id is None


def test_the_same_person_applying_again_is_pointed_out(db, client_as, make_user, rbac_admin):
    ids = []
    for phone in ("0241112233", "0249998877"):
        body = _application_body(phone=phone, ghana_card_number="GHA-123456789-0")
        ids.append(client_as(make_user()).post("/api/courier/application", json=body).json()["id"])
    detail = client_as(rbac_admin(MANAGER)).get(f"/api/admin/delivery/applications/{ids[1]}").json()
    [match] = detail["matches"]
    assert match["application_id"] == ids[0] and "ghana_card" in match["same"]


# --- records and accounts --------------------------------------------------


def test_removing_a_cancelled_order_keeps_the_evidence(db, live, client_as):
    live.order.status = "cancelled"
    db.commit()
    shopper = client_as(_shopper(db, live))
    assert shopper.delete(f"/api/orders/{live.order.id}").status_code in (200, 204)
    listed = shopper.get("/api/orders").json()
    listed = listed["items"] if isinstance(listed, dict) else listed
    assert str(live.order.id) not in [o["id"] for o in listed]
    assert db.scalar(select(DeliveryEvent.id).where(DeliveryEvent.delivery_id == live.delivery.id).limit(1))


def test_a_rider_cannot_disappear_with_a_parcel_or_their_details_left_behind(db, live, monkeypatch):
    import app.services.account_deletion_service as deletion

    gone: list[str] = []
    monkeypatch.setattr(deletion, "remove_private_document", gone.append)
    user, courier = live.rider_user, live.courier
    _verify_pickup(db, live)
    assert any("delivery" in reason for reason in deletion.deletion_blockers(db, user))
    _verify_dropoff(db, live)
    if _wallet(db, courier):
        assert any("rider wallet" in reason for reason in deletion.deletion_blockers(db, user))
    wallet = db.scalar(select(CourierWallet).where(CourierWallet.courier_id == courier.id))
    if wallet:
        wallet.available_balance, wallet.payout_account_number = 0, "0240000000"
    db.add(CourierApplication(user_id=user.id, status="approved", full_name="Kofi", phone_number="0240000000",
                              vehicle_type="motorbike", region="Greater Accra", city="Accra",
                              selfie_document_key=f"s3:odos/couriers/documents/{user.id}/a/b.jpg"))
    courier.current_latitude, courier.current_longitude = ACCRA
    db.flush()
    assert deletion.deletion_blockers(db, user) == []
    deletion.delete_account(db, user)
    db.refresh(courier)
    assert gone == [f"s3:odos/couriers/documents/{user.id}/a/b.jpg"]
    assert db.scalar(select(CourierApplication).where(CourierApplication.user_id == user.id)) is None
    assert courier.current_latitude is None and not courier.is_online and courier.status == "suspended"
    if wallet:
        db.refresh(wallet)
        assert wallet.payout_account_number is None


def test_a_phone_belongs_to_whoever_signed_in_last(db, make_user):
    from fastapi import HTTPException

    from app.controllers.notification_controller import register_expo_push_token

    first, second = make_user(), make_user()
    register_expo_push_token(db, first, "ExponentPushToken[abc]")
    register_expo_push_token(db, second, "ExponentPushToken[abc]")
    db.refresh(first)
    assert first.expo_push_token is None and second.expo_push_token == "ExponentPushToken[abc]"
    with pytest.raises(HTTPException):
        register_expo_push_token(db, second, "someone-elses")


def test_limits_hold_when_redis_is_down(monkeypatch):
    from fastapi import HTTPException

    from app.core import rate_limit

    class Down:
        def incr(self, _key):
            raise ConnectionError

    monkeypatch.setattr(rate_limit, "redis_is_enabled", lambda: True)
    monkeypatch.setattr(rate_limit, "get_redis", lambda: Down())
    rule = [rate_limit.RateLimitRule(f"t:{uuid.uuid4()}", "x", 2, 60)]
    for _ in range(2):
        rate_limit.enforce_rate_limits_with_memory_fallback(rule)
    with pytest.raises(HTTPException):
        rate_limit.enforce_rate_limits_with_memory_fallback(rule)


def test_a_caller_cannot_choose_their_own_address(monkeypatch):
    from types import SimpleNamespace

    from app.core import rate_limit

    request = SimpleNamespace(headers={"x-forwarded-for": "1.1.1.1, 9.9.9.9"}, client=None)
    monkeypatch.setattr(rate_limit.settings, "trusted_proxy_hops", 1)
    assert rate_limit.client_ip(request) == "9.9.9.9"


@pytest.mark.parametrize(
    ("key", "sent", "address"),
    [("k" * 32, "k" * 32, "5.5.5.5"), ("k" * 32, "guess", "9.9.9.9"), ("", "", "9.9.9.9"), ("k" * 32, "é", "9.9.9.9")],
)
def test_only_the_website_can_vouch_for_an_address(monkeypatch, key, sent, address):
    from types import SimpleNamespace

    from app.core import rate_limit

    monkeypatch.setattr(rate_limit.settings, "site_proxy_key", key)
    headers = {"x-odos-site-key": sent, "x-odos-client-ip": "5.5.5.5", "x-forwarded-for": "9.9.9.9"}
    assert rate_limit.client_ip(SimpleNamespace(headers=headers, client=None)) == address


@pytest.mark.parametrize("value", ["nan", "inf", "1e999", "abc"])
def test_a_shop_pin_must_be_a_number(value):
    from fastapi import HTTPException

    from app.routes.vendor import _parse_optional_float

    with pytest.raises(HTTPException):
        _parse_optional_float(value)


def test_an_open_connection_ends_with_its_token(monkeypatch):
    import asyncio

    from app.routes import realtime

    closed = []

    class Socket:
        async def close(self, code, reason):
            closed.append(code)

    answers = iter([uuid.uuid4(), None])
    monkeypatch.setattr(realtime, "RECHECK_SECONDS", 0)
    monkeypatch.setattr(realtime, "_resolve_websocket_user_id", lambda _token: next(answers))
    asyncio.run(realtime._close_when_token_ends(Socket(), "t"))
    assert closed == [4401]


def test_tokens_stay_out_of_the_log(caplog):
    import logging

    from app.core.log_redaction import hide_tokens_in_logs

    hide_tokens_in_logs()
    log = logging.getLogger("uvicorn.error")
    log.propagate = True
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        log.info('%s - "WebSocket %s" [accepted]', "1.1.1.1", "/api/ws?v=1&token=secret.jwt&x=2")
    assert "secret" not in caplog.text and "token=[hidden]&x=2" in caplog.text


def test_blocking_an_account_takes_the_rider_off_duty(db, live):
    from app.services.delivery_realtime import eligible_riders

    assert live.rider_user.id in {r.user_id for r in eligible_riders(db, None)}
    live.rider_user.is_active = False
    db.flush()
    assert live.rider_user.id not in {r.user_id for r in eligible_riders(db, None)}
    assert isinstance(live.rider_user, User)
