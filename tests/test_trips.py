"""One order from several shops, carried by one rider."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from app.models import (
    Courier,
    CourierWalletTransaction,
    Delivery,
    DeliveryOffer,
    DeliveryTrip,
    NotificationEvent,
    Order,
    OrderItem,
    OrderPackage,
    Product,
    RiderAlert,
)
from app.services import delivery_codes as codes
from app.services import trip_service as trips
from tests.conftest import requires_db
from tests.test_delivery_stage1 import (  # noqa: F401  (fixtures)
    _zone,
    clean_zones,
    client_as,
    dispatch_on,
    make_rider,
    make_vendor,
    rbac_admin,
)

pytestmark = requires_db

SHOP_A, SHOP_B, SHOP_C = (5.6037, -0.1870), (5.6100, -0.1800), (5.6150, -0.1950)
HOME = (5.6400, -0.1550)
STAFF = {"dashboard.view", "delivery.view", "delivery.assign", "delivery.update_status", "delivery.view_proof"}


@pytest.fixture
def basket(db, make_vendor, make_user):  # noqa: F811
    """A paid order from shops near each other, grouped into one ODOS trip."""

    def _make(*pins, grouped=True, method="economy", size="small", home=HOME):
        shopper = make_user()
        pins = pins or (SHOP_A, SHOP_B)
        order = Order(
            order_number=f"ORD-{uuid.uuid4().hex[:8].upper()}", user_id=shopper.id, subtotal_amount=50.0 * len(pins),
            shipping_amount=18, total_amount=50.0 * len(pins) + 18, address_full_name="Ama Buyer",
            address_phone="0201234567", address_street="7 Oxford Street", address_city="Accra",
            address_region="Greater Accra", address_latitude=home[0], address_longitude=home[1],
            payment_type="card", payment_label="Card", status="processing", payment_status="paid",
            vendor_status="confirmed", inventory_state="reserved", delivery_method=method,
        )
        owners = []
        for number, pin in enumerate(pins, start=1):
            owner, store = make_vendor(lat=pin[0], lng=pin[1])
            product = Product(
                id=f"p-{uuid.uuid4().hex[:10]}", title=f"Thing {number}", price=50.0, image_key="k", stock=5,
                status="active", is_active=True, vendor_user_id=owner.id, store_id=store.id, package_size=size,
            )
            db.add(product)
            order.items.append(
                OrderItem(product_id=product.id, title=product.title, quantity=1, unit_price=50.0, line_total=50.0,
                          vendor_user_id=owner.id, store_id=store.id)
            )
            order.packages.append(
                OrderPackage(vendor_user_id=owner.id, store_id=store.id, store_name=store.title,
                             package_number=number, vendor_status="processing", items_subtotal=50.0,
                             delivery_fee=18 / len(pins), trip_group=1 if grouped else None)
            )
            owners.append(owner)
        db.add(order)
        db.flush()
        return shopper, order, owners

    return _make


@pytest.fixture
def road(db, client_as, make_rider):  # noqa: F811
    """Everyone's taps, over the API."""

    class Road:
        def __init__(self):
            self.user, self.rider = make_rider()

        def as_rider(self, method, path, body=None, user=None):
            return getattr(client_as(user or self.user), method)(
                f"/api/courier{path}", **({"json": body} if body is not None else {})
            )

        def pack(self, owner, order, **extra):
            return client_as(owner).patch(f"/api/vendor/orders/{order.id}/status", json={"status": "ready", **extra})

        def pool(self, user=None):
            return self.as_rider("get", "/pool", user=user).json()

        def take(self):
            [offer] = self.pool()
            answer = self.as_rider("post", f"/pool/{offer['id']}/claim")
            assert answer.status_code == 200, answer.text
            return offer

        def now(self, user=None):
            return self.as_rider("get", "/deliveries/active", user=user).json()

        def tap(self, step, delivery=None, **body):
            return self.as_rider("post", f"/deliveries/{(delivery or self.now())['id']}/{step}", body or {})

        def collect(self):
            step = self.now()
            code = codes.pickup_code_for_holder(db.get(Delivery, uuid.UUID(step["id"])))
            answer = self.as_rider("post", f"/deliveries/{step['id']}/verify-pickup", {"code": code})
            assert answer.status_code == 200, answer.text
            return answer.json()

        def hand_over(self, code):
            return self.as_rider("post", f"/deliveries/{self.now()['id']}/verify-dropoff", {"code": code})

        def shopper_code(self, shopper, order):
            packages = client_as(shopper).get(f"/api/orders/{order.id}").json()["packages"]
            return {(p["delivery"] or {}).get("dropoff_code") for p in packages if p["vendor_status"] != "cancelled"}

    return Road()


def _ready(road, order, owners):
    for owner in owners:
        assert road.pack(owner, order).status_code == 200


def _ready_early(db, road, order, owners):
    """The second shop is still packing, but says it's nearly done."""
    order.packages[1].ready_by = datetime.now(UTC) + timedelta(minutes=5)
    order.packages[1].vendor_status = "confirmed"
    db.flush()
    assert road.pack(owners[0], order).status_code == 200


def _paid(db, courier):
    return round(
        sum(
            float(t.amount) for t in db.scalars(
                select(CourierWalletTransaction).where(CourierWalletTransaction.courier_id == courier.id)
            )
        ), 2,
    )


# --- The good day -----------------------------------------------------------


def test_one_rider_one_code_one_visit(db, basket, road, client_as):  # noqa: F811
    _zone(db)
    shopper, order, owners = basket()
    road.pack(owners[0], order)
    assert road.pool() == [], "nobody is sent until the second shop is ready"
    road.pack(owners[1], order)

    offer = road.take()
    assert len(offer["stops"]) == 2 and offer["item_count"] == 2
    trip = db.scalar(select(DeliveryTrip))
    assert offer["rider_pay_amount"] == trip.rider_pay_amount
    shares = [d.rider_pay_amount for d in trips.members(db, trip)]
    assert round(sum(shares), 2) == trip.rider_pay_amount

    step = road.now()
    assert [s["kind"] for s in step["trip"]["stops"]] == ["shop", "shop", "door"]
    assert step["trip"]["stops"][2]["latitude"] is None, "the customer's pin waits until all is collected"
    door = step["trip"]["stops"][2]
    assert [p["number"] for p in door["parts"]] == door["packages"] and all(p["shop"] for p in door["parts"])
    assert {p["order_number"] for s in step["trip"]["stops"] for p in s["parts"]} == {order.order_number}
    road.tap("start-pickup")
    road.tap("arrive-at-pickup")
    first = road.collect()
    assert "start_dropoff" not in first["allowed_intents"]
    refused = road.tap("start-dropoff", first)
    assert refused.status_code == 409 and "every shop" in refused.json()["detail"]

    assert road.now()["id"] != first["id"], "straight on to the second shop"
    road.collect()
    [code] = road.shopper_code(shopper, order)
    assert code

    road.tap("start-dropoff")
    road.tap("arrive-at-customer")
    done = road.hand_over(code)
    assert done.status_code == 200, done.text
    assert done.json()["trip"]["earned"] == trip.rider_pay_amount, "the finish screen says what the trip paid"
    db.refresh(order)
    assert order.status == "delivered" and {p.delivery_status for p in order.packages} == {"delivered"}
    assert road.now() is None
    assert _paid(db, road.rider) == trip.rider_pay_amount
    parts = [t for t in road.as_rider("get", "/wallet/transactions").json()["items"] if t["kind"] == "delivery_settlement"]
    assert len({t["shop"] for t in parts}) == len(parts) == 2, "the two parts say which shop each is for"
    db.refresh(road.rider)
    assert road.rider.total_deliveries == 1, "one door is one delivery"
    db.refresh(trip)
    assert trip.status == "done"


def test_shops_in_a_group_dont_send_it_themselves(db, basket, road, client_as):  # noqa: F811
    _zone(db)
    _, order, owners = basket()
    road.pack(owners[0], order)
    client = client_as(owners[0])
    sent = client.patch(f"/api/vendor/orders/{order.id}/status", json={"status": "out_for_delivery"})
    asked = client.post(f"/api/vendor/orders/{order.id}/request-courier")
    assert sent.status_code == asked.status_code == 409
    assert "One ODOS rider" in sent.json()["detail"]


def test_a_rider_is_looked_for_before_the_last_shop_finishes(db, basket, road, client_as):  # noqa: F811
    _zone(db)
    _, order, owners = basket()
    order.packages[1].vendor_status = "confirmed"
    db.flush()
    road.pack(owners[0], order)
    client_as(owners[1]).patch(
        f"/api/vendor/orders/{order.id}/status", json={"status": "processing", "ready_in_minutes": 30}
    )
    assert road.pool() == []
    order.packages[1].ready_by = datetime.now(UTC) + timedelta(minutes=8)
    db.flush()
    trips.offer_ahead(db, datetime.now(UTC))
    assert len(road.pool()) == 1


# --- Shops that are late or pull out -----------------------------------------


def test_a_late_shop_is_reminded_then_left_to_follow(db, basket, road):
    _zone(db)
    _, order, owners = basket()
    road.pack(owners[0], order)
    now = datetime.now(UTC)
    trips.chase_late_shops(db, now + timedelta(minutes=25))
    assert order.packages[1].late_reminded_at is not None and road.pool() == []
    trips.chase_late_shops(db, now + timedelta(minutes=50))
    assert len(road.pool()) == 1
    road.take()
    road.pack(owners[1], order)
    rows = db.scalars(select(Delivery).where(Delivery.order_id == order.id)).all()
    assert len(rows) == 2 and len({d.trip_id or d.id for d in rows}) == 2


def test_a_shop_cancelling_before_a_rider_is_found_lowers_the_pay(db, basket, road, client_as):  # noqa: F811
    _zone(db)
    _, order, owners = basket()
    _ready_early(db, road, order, owners)
    before = road.pool()[0]["rider_pay_amount"]
    gone = client_as(owners[1]).patch(f"/api/vendor/orders/{order.id}/status", json={"status": "cancelled"})
    assert gone.status_code == 200
    [offer] = road.pool()
    assert offer["rider_pay_amount"] < before and len(offer["stops"]) == 1


def test_a_shop_cancelling_after_keeps_the_riders_pay(db, basket, road, client_as):  # noqa: F811
    _zone(db)
    shopper, order, owners = basket()
    _ready_early(db, road, order, owners)
    promised = road.take()["rider_pay_amount"]
    gone = client_as(owners[1]).patch(f"/api/vendor/orders/{order.id}/status", json={"status": "cancelled"})
    assert gone.status_code == 200
    road.collect()
    [code] = road.shopper_code(shopper, order)
    road.tap("start-dropoff")
    assert road.hand_over(code).status_code == 200
    assert _paid(db, road.rider) == promised


def test_the_rider_leaves_a_slow_shop_behind(db, basket, road, make_rider):  # noqa: F811
    _zone(db)
    _, order, owners = basket()
    _ready(road, order, owners)
    promised = road.take()["rider_pay_amount"]
    road.tap("arrive-at-pickup")
    step = road.now()
    assert road.as_rider("post", f"/deliveries/{step['id']}/leave-behind", {}).status_code == 409
    waiting = db.get(Delivery, uuid.UUID(step["id"]))
    waiting.arrived_at_pickup_at = datetime.now(UTC) - timedelta(minutes=16)
    waiting.pickup_distance_m = 20
    db.flush()
    after = road.as_rider("post", f"/deliveries/{step['id']}/leave-behind", {})
    assert after.status_code == 200, after.text
    assert after.json()["id"] != step["id"]
    db.refresh(waiting)
    assert waiting.status == "offered" and waiting.courier_id is None and waiting.trip_id is None
    assert _paid(db, road.rider) == 2.0, "sixteen minutes at the shop, ten of them free"
    left = db.scalars(select(Delivery).where(Delivery.courier_id == road.rider.id)).one()
    assert left.rider_pay_amount == left.rider_pay_breakdown["total"] == promised
    assert left.rider_pay_breakdown["packages"] == 1
    assert len({p.trip_group for p in order.packages}) == 2, "the shopper is told of two visits"
    assert road.pool() == [], "not asked again about the shop they just left"


# --- Trouble at the door ------------------------------------------------------


def test_nobody_home_then_a_new_code_for_everything(db, basket, road):
    _zone(db)
    shopper, order, owners = basket()
    _ready(road, order, owners)
    road.take()
    road.collect()
    road.collect()
    [old] = road.shopper_code(shopper, order)
    road.tap("start-dropoff")
    road.tap("arrive-at-customer")
    assert road.tap("report-customer-unavailable", reason="customer_unavailable").status_code == 200
    assert {d.status for d in db.scalars(select(Delivery))} == {"customer_unavailable"}
    road.tap("start-dropoff")
    [new] = road.shopper_code(shopper, order)
    assert road.hand_over(old if old != new else "0000").status_code == 422
    assert road.hand_over(new).status_code == 200


def test_the_shopper_refuses_one_package_and_takes_the_rest(db, basket, road, client_as):  # noqa: F811
    _zone(db)
    shopper, order, owners = basket()
    _ready(road, order, owners)
    road.take()
    road.collect()
    road.collect()
    road.tap("start-dropoff")
    road.tap("arrive-at-customer")
    refused = road.now()
    assert road.tap("fail-delivery", refused, reason="customer_refused", only_this=True).status_code == 200
    door = road.now()["trip"]["stops"][-1]
    assert len(door["packages"]) == len(door["parts"]) == 1, "the rider hands over only what is wanted"
    [code] = road.shopper_code(shopper, order) - {None}
    assert road.hand_over(code).status_code == 200
    back = road.now()
    assert back["id"] == refused["id"] and back["status"] == "return_required"
    trip = db.get(DeliveryTrip, uuid.UUID(back["trip"]["id"]))
    assert trip.status == "active"
    assert sorted(p.delivery_status for p in order.packages) == ["delivered", "out_for_delivery"]
    [waiting] = [p for p in order.packages if p.delivery_status != "delivered"]
    shop = next(owner for owner in owners if owner.id == waiting.vendor_user_id)
    assert client_as(shop).post(f"/api/vendor/orders/{order.id}/confirm-return").status_code == 200
    assert len({p.trip_group for p in order.packages}) == 2, "it goes out again by itself"
    db.refresh(trip)
    assert (trip.status, trip.finished_at is not None) == ("done", True), "the trip ends with its last package back"


def test_a_trip_ends_when_its_last_package_is_lost(db, basket, road, client_as, rbac_admin):  # noqa: F811
    _zone(db)
    _, order, owners = basket()
    _ready(road, order, owners)
    road.take()
    road.collect()
    road.collect()
    trip = db.get(DeliveryTrip, uuid.UUID(road.now()["trip"]["id"]))
    staff = client_as(rbac_admin(STAFF | {"delivery.manage_personnel"}))
    packages = list(db.scalars(select(Delivery).where(Delivery.trip_id == trip.id)))
    for left, delivery in zip(("active", "done"), packages, strict=True):
        answer = staff.post(f"/api/admin/delivery/deliveries/{delivery.id}/report-lost", json={"reason": "Phone off"})
        assert answer.status_code == 200, answer.text
        db.refresh(trip)
        assert trip.status == left


def test_five_wrong_codes_lock_every_package(db, basket, road):
    _zone(db)
    shopper, order, owners = basket()
    _ready(road, order, owners)
    road.take()
    road.collect()
    road.collect()
    [code] = road.shopper_code(shopper, order)
    road.tap("start-dropoff")
    wrong = "0000" if code != "0000" else "1111"
    for _ in range(5):
        assert road.hand_over(wrong).status_code == 422
    for each in db.scalars(select(Delivery)):
        answer = road.as_rider("post", f"/deliveries/{each.id}/verify-dropoff", {"code": code})
        assert answer.status_code == 422 and answer.json()["locked"]


# --- Riders -------------------------------------------------------------------


def test_the_trip_can_be_handed_back_only_before_collecting(db, basket, road, make_rider):  # noqa: F811
    _zone(db)
    _, order, owners = basket()
    _ready(road, order, owners)
    road.take()
    assert road.tap("release", reason="bike_trouble").status_code == 200
    assert {d.status for d in db.scalars(select(Delivery))} == {"offered"}
    other, _ = make_rider(name="Yaw Owusu")
    [offer] = road.pool(other)
    assert len(offer["stops"]) == 2
    road.user, road.rider = other, db.scalar(select(Courier).where(Courier.user_id == other.id))
    road.take()
    first = road.collect()
    refused = road.tap("release", first, reason="bike_trouble")
    assert refused.status_code == 409


def test_one_request_at_a_time(db, basket, road):
    _zone(db)
    for _ in range(2):
        _, order, owners = basket()
        _ready(road, order, owners)
    assert len(db.scalars(select(DeliveryOffer).where(DeliveryOffer.status == "open")).all()) == 2
    [first] = road.pool()
    road.as_rider("post", f"/offers/{first['id']}/decline", {})
    [second] = road.pool()
    assert second["id"] != first["id"]


def test_a_breakdown_with_packages_on_board(db, basket, road, make_rider, client_as, rbac_admin):  # noqa: F811
    _zone(db)
    shopper, order, owners = basket()
    _ready(road, order, owners)
    promised = road.take()["rider_pay_amount"]
    nothing = road.as_rider("post", "/alerts", {"kind": "breakdown"})
    assert nothing.status_code == 409
    road.collect()
    home = road.as_rider("post", "/alerts", {"kind": "breakdown", "latitude": SHOP_B[0], "longitude": SHOP_B[1]}).json()
    assert home["help"]["role"] == "waiting" and home["help"]["code"] is None
    alert = db.scalar(select(RiderAlert))

    second, courier = make_rider(name="Yaw Owusu")
    staff = client_as(rbac_admin(STAFF))
    sent = staff.post(f"/api/admin/delivery/alerts/{alert.id}/rescue", json={"courier_id": str(courier.id)})
    assert sent.status_code == 200, sent.text
    assert "code" not in sent.json()
    code = road.as_rider("get", "/home").json()["help"]["code"]
    assert road.as_rider("get", "/home", user=second).json()["help"]["code"] is None
    wrong = "0000" if code != "0000" else "1111"
    path = f"/alerts/{alert.id}/take-over"
    assert road.as_rider("post", path, {"code": wrong}, user=second).status_code == 422
    assert road.as_rider("post", path, {"code": code}, user=second).status_code == 200
    assert road.now() is None and road.now(second) is not None
    assert db.scalar(
        select(NotificationEvent).where(
            NotificationEvent.user_id == road.user.id, NotificationEvent.title.like("%has the packages")
        )
    ), "the first rider hears it's done"

    earned = _paid(db, road.rider)
    assert 0 < earned < promised
    road.user, road.rider = second, courier
    road.collect()
    [shopper_code] = road.shopper_code(shopper, order)
    road.tap("start-dropoff")
    assert road.hand_over(shopper_code).status_code == 200
    assert _paid(db, courier) >= round(promised / 2, 2)


def test_nobody_in_a_breakdown_is_sent_other_work(db, basket, road, make_rider, client_as, rbac_admin):  # noqa: F811
    _zone(db)
    _, order, owners = basket()
    _ready(road, order, owners)
    road.take()
    road.collect()
    road.as_rider("post", "/alerts", {"kind": "breakdown"})
    alert = db.scalar(select(RiderAlert))
    (second, helper), (_, third) = make_rider(name="Yaw Owusu"), make_rider(name="Efua Mensah")

    def send(courier):
        return client_as(rbac_admin(STAFF)).post(
            f"/api/admin/delivery/alerts/{alert.id}/rescue", json={"courier_id": str(courier.id)}
        )

    assert send(helper).status_code == 200
    from app.services.rider_matching import busy_couriers, may_take_another

    assert {road.rider.id, helper.id} <= set(db.scalars(busy_couriers(db)))
    assert not may_take_another(db, helper) and not may_take_another(db, road.rider)
    assert may_take_another(db, third)

    assert send(third).status_code == 200, "a different rider can be sent instead"
    assert may_take_another(db, helper) and not may_take_another(db, third)
    assert road.as_rider("get", "/home", user=second).json()["help"] is None


def test_a_rider_whose_bike_works_again_carries_on(db, basket, road, make_rider, client_as, rbac_admin):  # noqa: F811
    _zone(db)
    _, order, owners = basket()
    _ready(road, order, owners)
    road.take()
    road.collect()
    road.as_rider("post", "/alerts", {"kind": "breakdown"})
    alert = db.scalar(select(RiderAlert))
    second, helper = make_rider(name="Yaw Owusu")
    client_as(rbac_admin(STAFF)).post(
        f"/api/admin/delivery/alerts/{alert.id}/rescue", json={"courier_id": str(helper.id)}
    )
    assert road.as_rider("post", f"/alerts/{alert.id}/ride-on", user=second).status_code == 404, "only the one who stopped"
    home = road.as_rider("post", f"/alerts/{alert.id}/ride-on")
    assert home.status_code == 200 and home.json()["help"] is None
    assert road.as_rider("get", "/home", user=second).json()["help"] is None
    road.collect()
    assert road.tap("start-dropoff").status_code == 200


def test_a_sofa_is_not_put_on_a_motorbike(db, basket, road):
    _zone(db)
    _, order, owners = basket(size="large")
    road.rider.current_latitude, road.rider.current_longitude = SHOP_A
    road.rider.location_updated_at = datetime.now(UTC)
    db.flush()
    _ready(road, order, owners)
    from app.services.rider_matching import candidates

    [found] = candidates(db, db.scalar(select(Delivery)))
    assert not found.suited


# --- A shop on its own ----------------------------------------------------------


def test_the_customer_collects_with_a_code(db, basket, road, client_as):  # noqa: F811
    shopper, order, [owner] = basket(SHOP_A, grouped=False, method="collect")
    client_as(owner)
    assert road.pack(owner, order).json()["needs_customer_code"] is True
    assert db.scalar(select(Delivery)) is None, "no rider is sent"
    [package] = client_as(shopper).get(f"/api/orders/{order.id}").json()["packages"]
    code = package["handover_code"]
    shop = client_as(owner)
    assert "handover_code" not in shop.get(f"/api/vendor/orders/{order.id}").text
    assert shop.patch(f"/api/vendor/orders/{order.id}/status", json={"status": "out_for_delivery"}).status_code == 409
    wrong = "0000" if code != "0000" else "1111"
    assert shop.post(f"/api/vendor/orders/{order.id}/handover", json={"code": wrong}).status_code == 422
    done = shop.post(f"/api/vendor/orders/{order.id}/handover", json={"code": code})
    assert done.status_code == 200 and done.json()["status"] == "delivered", done.text


def test_the_shops_own_person_finishes_with_a_code(db, basket, road, client_as):  # noqa: F811
    shopper, order, [owner] = basket(SHOP_A, grouped=False)
    road.pack(owner, order)
    shop = client_as(owner)
    sent = shop.patch(f"/api/vendor/orders/{order.id}/status", json={"status": "out_for_delivery"}).json()
    assert sent["needs_customer_code"] is True
    [package] = client_as(shopper).get(f"/api/orders/{order.id}").json()["packages"]
    for _ in range(5):
        client_as(owner).post(
            f"/api/vendor/orders/{order.id}/handover",
            json={"code": "0000" if package["handover_code"] != "0000" else "1111"},
        )
    [locked] = client_as(shopper).get(f"/api/orders/{order.id}").json()["packages"]
    assert locked["handover_code"] is None and locked["handover_code_locked"] is True
    fresh = client_as(shopper).post(f"/api/orders/{order.id}/packages/{package['id']}/new-code")
    [package] = fresh.json()["packages"]
    done = client_as(owner).post(f"/api/vendor/orders/{order.id}/handover", json={"code": package["handover_code"]})
    assert done.status_code == 200 and done.json()["status"] == "delivered"


def test_two_shops_hand_over_at_the_same_moment(db, basket, road, client_as):  # noqa: F811
    """The one that waited for the other must not work from what it read before."""
    shopper, order, [first, second] = basket(SHOP_A, SHOP_B, grouped=False, method="collect")
    road.pack(first, order)
    road.pack(second, order)
    codes_ = {p["package_number"]: p["handover_code"] for p in client_as(shopper).get(f"/api/orders/{order.id}").json()["packages"]}
    assert [p.vendor_status for p in order.packages] == ["ready", "ready"]
    db.execute(
        update(OrderPackage).where(OrderPackage.order_id == order.id, OrderPackage.package_number == 1)
        .values(vendor_status="delivered", delivery_status="delivered", delivered_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    done = client_as(second).post(f"/api/vendor/orders/{order.id}/handover", json={"code": codes_[2]})
    assert done.status_code == 200, done.text
    assert (order.status, order.delivery_status) == ("delivered", "delivered")


def test_saying_ready_again_is_not_five_more_guesses(db, basket, road, client_as):  # noqa: F811
    shopper, order, [owner] = basket(SHOP_A, grouped=False, method="collect")
    road.pack(owner, order)
    [package] = client_as(shopper).get(f"/api/orders/{order.id}").json()["packages"]
    code = package["handover_code"]
    path = f"/api/vendor/orders/{order.id}/handover"
    for _ in range(5):
        client_as(owner).post(path, json={"code": "0000" if code != "0000" else "1111"})
    told = len(db.scalars(select(NotificationEvent).filter_by(user_id=shopper.id)).all())
    assert road.pack(owner, order).status_code == 200, "a second tap is not an error"
    assert client_as(owner).post(path, json={"code": code}).status_code == 409, "still locked"
    assert len(db.scalars(select(NotificationEvent).filter_by(user_id=shopper.id)).all()) == told


@pytest.mark.parametrize("held_by", ["customer", "odos"])
def test_a_shop_says_it_is_coming_only_when_it_is(db, basket, road, client_as, held_by):  # noqa: F811
    _zone(db)
    _, order, [owner] = basket(SHOP_A, grouped=False, method="collect" if held_by == "customer" else "economy")
    road.pack(owner, order)
    if held_by == "odos":
        assert client_as(owner).post(f"/api/vendor/orders/{order.id}/request-courier").status_code == 200
        road.take()
    assert client_as(owner).post(f"/api/vendor/orders/{order.id}/notify-departure").status_code == 409


# --- Nobody is left waiting for a rider who isn't coming ------------------------


def test_a_package_odos_calls_off_is_the_shops_again(db, basket, road, client_as, rbac_admin):  # noqa: F811
    _zone(db)
    _, order, owners = basket()
    _ready(road, order, owners)
    called_off = db.scalar(select(Delivery).where(Delivery.vendor_id == order.packages[0].store_id))
    answer = client_as(rbac_admin(STAFF)).post(
        f"/api/admin/delivery/deliveries/{called_off.id}/cancel", json={"reason": "The shop asked"}
    )
    assert answer.status_code == 200, answer.text
    told = db.scalars(select(NotificationEvent).filter_by(user_id=owners[0].id)).all()
    assert any("isn't collecting" in n.title for n in told)
    shop = client_as(owners[0])
    assert shop.get(f"/api/vendor/orders/{order.id}").json()["odos_collects"] is False
    sent = shop.patch(f"/api/vendor/orders/{order.id}/status", json={"status": "out_for_delivery"})
    assert sent.status_code == 200, sent.text
    assert len(road.pool()) == 1, "the other shop's package still goes with a rider"


def test_a_trip_nobody_took_can_be_asked_for_again(db, basket, road, client_as):  # noqa: F811
    from app.services.delivery_dispatch_service import expire_stale_offers

    _zone(db)
    _, order, owners = basket()
    _ready(road, order, owners)
    path = f"/api/vendor/orders/{order.id}"
    assert client_as(owners[1]).get(path).json()["delivery"]["can_ask_again"] is False
    expire_stale_offers(db, now=datetime.now(UTC) + timedelta(minutes=30))
    assert road.pool() == []
    for owner in owners:
        told = db.scalars(select(NotificationEvent).filter_by(user_id=owner.id)).all()
        [notice] = [n for n in told if n.title == "No rider has taken this order"]
        assert "deliver it yourself" not in notice.body, "a shop on a trip can't"
    assert client_as(owners[1]).get(path).json()["delivery"]["can_ask_again"] is True
    assert client_as(owners[1]).post(f"{path}/request-courier").status_code == 200
    road.rider.is_online = True
    db.flush()
    [offer] = road.pool()
    assert len(offer["stops"]) == 2, "still one rider for everything"


def test_a_whole_trip_brought_back_can_be_sent_again(db, basket, road, client_as):  # noqa: F811
    _zone(db)
    _, order, owners = basket()
    _ready(road, order, owners)
    road.take()
    road.collect()
    road.collect()
    road.tap("start-dropoff")
    road.tap("arrive-at-customer")
    assert road.tap("fail-delivery", reason="customer_refused").status_code == 200
    for owner in owners:
        path = f"/api/vendor/orders/{order.id}"
        assert client_as(owner).post(f"{path}/confirm-return").status_code == 200
        again = client_as(owner).patch(f"{path}/status", json={"status": "out_for_delivery"})
        assert again.status_code == 200, again.text


def test_a_trip_refused_at_the_door_pays_for_every_package_brought_back(db, basket, road, client_as):  # noqa: F811
    _zone(db)
    _, order, owners = basket()
    _ready(road, order, owners)
    road.take()
    road.collect()
    road.collect()
    road.tap("start-dropoff")
    here = {"latitude": HOME[0], "longitude": HOME[1], "accuracy": 10}
    assert road.as_rider("patch", "/location", here).status_code == 204
    road.tap("arrive-at-customer")
    assert road.tap("fail-delivery", reason="customer_refused").status_code == 200
    for owner in owners:
        assert client_as(owner).post(f"/api/vendor/orders/{order.id}/confirm-return").status_code == 200
    back = db.scalars(select(Delivery).where(Delivery.order_id == order.id)).all()
    assert [d.failed_trip_review for d in back] == [None, None]
    assert _paid(db, road.rider) == round(sum(round(d.rider_pay_amount / 2, 2) for d in back), 2)


def test_the_shopper_is_told_when_their_code_is_locked(db, basket, road, client_as):  # noqa: F811
    _zone(db)
    shopper, order, [owner] = basket(SHOP_A, grouped=False)
    road.pack(owner, order)
    client_as(owner).post(f"/api/vendor/orders/{order.id}/request-courier")
    road.take()
    road.collect()
    def seen():
        return client_as(shopper).get(f"/api/orders/{order.id}").json()["packages"][0]["delivery"]

    code = seen()["dropoff_code"]
    assert seen()["dropoff_code_locked"] is False
    for _ in range(5):
        road.hand_over("0000" if code != "0000" else "1111")
    assert (seen()["dropoff_code"], seen()["dropoff_code_locked"]) == (None, True)


def test_a_text_never_leaves_without_a_key(monkeypatch):
    from app.core.config import settings
    from app.services import arkesel_service

    monkeypatch.setattr(settings, "arkesel_api_key", "")
    monkeypatch.setattr(arkesel_service.httpx, "post", lambda *a, **k: pytest.fail("it went out"))
    with pytest.raises(arkesel_service.ArkeselSmsError):
        arkesel_service.send_sms(phone_number="0200000000", message="hello")


def test_what_the_shopper_reads_while_a_rider_has_it(db, basket, road, client_as):  # noqa: F811
    _zone(db)
    shopper, order, [owner] = basket(SHOP_A, grouped=False)
    road.pack(owner, order)
    client_as(owner).post(f"/api/vendor/orders/{order.id}/request-courier")
    road.take()
    road.collect()
    seen = client_as(shopper).get(f"/api/orders/{order.id}").json()
    assert seen["tracking_eta"] == "Out for delivery · with your rider"
    road.tap("start-dropoff")
    road.tap("arrive-at-customer")
    road.tap("report-customer-unavailable", reason="customer_unavailable")
    seen = client_as(shopper).get(f"/api/orders/{order.id}").json()["packages"][0]["delivery"]
    assert seen["rider_phone"], "they are told to call the rider"


def test_a_package_in_a_shop_riders_hands_is_not_rescheduled(db, basket, road, client_as, make_rider):  # noqa: F811
    _zone(db)
    shopper, order, [owner] = basket(SHOP_A, grouped=False)
    road.user, road.rider = make_rider(vendor_id=order.packages[0].store_id)
    road.pack(owner, order)
    given = client_as(owner).post(f"/api/vendor/orders/{order.id}/rider", json={"courier_id": str(road.rider.id)})
    assert given.status_code == 200, given.text
    road.collect()
    asked = client_as(shopper).post(f"/api/orders/{order.id}/reschedule", json={"note": "tomorrow"})
    assert asked.status_code == 409
    assert order.packages[0].delivery_status == "out_for_delivery"
