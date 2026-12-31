"""What an honest rider runs into over a working week: every rider who did
part of a delivery is paid for that part, once, and is told how it ended."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.models import CourierWalletTransaction, CourierWithdrawalRequest, NotificationEvent
from app.services import delivery_settlement_service as money
from tests.conftest import requires_db
from tests.test_delivery_stage1 import (  # noqa: F401  (fixtures)
    DELIVERY_MANAGER,
    clean_zones,
    client_as,
    dispatch_on,
    make_paid_order,
    make_rider,
    make_vendor,
    rbac_admin,
)
from tests.test_delivery_stage2 import run, sentinel_codes  # noqa: F401  (fixtures)
from tests.test_idempotent_creates import redis  # noqa: F401  (fixture)
from tests.test_rider_matching import _pool, near, offered  # noqa: F401  (fixtures)

pytestmark = requires_db


def _rows(db, courier, kind):
    return db.scalar(
        select(func.count()).select_from(CourierWalletTransaction).where(
            CourierWalletTransaction.courier_id == courier.id, CourierWalletTransaction.kind == kind
        )
    )


def _stand_at_the_shop(delivery, minutes):
    delivery.arrived_at_pickup_at = datetime.now(UTC) - timedelta(minutes=minutes)
    delivery.pickup_distance_m = 20


def test_both_riders_kept_waiting_are_paid_and_neither_twice(db, run, make_rider):  # noqa: F811
    r = run()
    _, second = make_rider()
    _stand_at_the_shop(r.delivery, 21)
    assert float(money.credit_waiting_time(db, r.delivery).amount) == 3
    r.delivery.courier_id = second.id
    db.flush()
    assert float(money.credit_waiting_time(db, r.delivery).amount) == 3
    assert money.credit_waiting_time(db, r.delivery) is None
    assert _rows(db, r.courier, "waiting") == _rows(db, second, "waiting") == 1


def test_the_delivery_shows_the_extra_pay_of_the_rider_who_has_it(db, run, make_rider, client_as):  # noqa: F811
    r = run()
    _stand_at_the_shop(r.delivery, 21)
    money.credit_waiting_time(db, r.delivery)
    url = f"/api/courier/deliveries/{r.delivery.id}"
    assert client_as(r.rider_user).get(url).json()["delivery"]["extra_pay"] == 3
    other_user, other = make_rider()
    r.delivery.courier_id = other.id
    db.flush()
    assert client_as(other_user).get(url).json()["delivery"]["extra_pay"] == 0


def test_a_rider_called_off_at_the_shop_is_paid_and_told_once(db, run):  # noqa: F811
    r = run()
    _stand_at_the_shop(r.delivery, 2)
    amount = float(money.credit_wasted_trip(db, r.delivery).amount)
    assert money.credit_wasted_trip(db, r.delivery) is None
    told = db.scalars(
        select(NotificationEvent).where(
            NotificationEvent.user_id == r.rider_user.id, NotificationEvent.kind == "courier_earning"
        )
    ).all()
    assert [t.title for t in told] == [f"You earned GH₵{amount:.2f}"]


def test_a_request_let_pass_does_not_hide_the_next_one(db, near, offered, client_as):  # noqa: F811
    user, courier = near(0.5)
    _, _, first, _ = offered()
    _, _, second, _ = offered()
    first.created_at = datetime.now(UTC) - timedelta(minutes=5)
    db.flush()
    assert [o["id"] for o in _pool(client_as, user)] == [str(first.id)]
    first.missed_courier_ids = [str(courier.id)]
    db.flush()
    assert [o["id"] for o in _pool(client_as, user)] == [str(second.id)]
    assert client_as(user).post(f"/api/courier/pool/{second.id}/claim").status_code == 200


def test_a_rider_hears_that_the_package_was_reported_lost(db, run, client_as, rbac_admin):  # noqa: F811
    from tests.test_delivery_stage2 import _verify_pickup

    r = run()
    _verify_pickup(db, r)
    answer = client_as(rbac_admin(DELIVERY_MANAGER)).post(
        f"/api/admin/delivery/deliveries/{r.delivery.id}/report-lost", json={"reason": "Never arrived"}
    )
    assert answer.status_code == 200, answer.text
    titles = db.scalars(select(NotificationEvent.title).where(NotificationEvent.user_id == r.rider_user.id)).all()
    assert titles.count("A package was reported lost") == 1


@pytest.mark.parametrize("key", ["one-request", None])
def test_a_withdrawal_sent_twice_is_asked_once(db, make_rider, client_as, redis, key):  # noqa: F811
    user, courier = make_rider()
    wallet = money.lock_courier_wallet(db, courier.id)
    wallet.available_balance = 100
    db.flush()
    headers = {"Idempotency-Key": key} if key else {}
    body = {"amount": 40, "momo_number": "0244123456", "network": "mtn"}
    answers = [client_as(user).post("/api/courier/wallet/withdrawals", json=body, headers=headers) for _ in range(2)]
    assert [a.status_code for a in answers] == [201, 201], answers[-1].text
    asked = db.scalar(
        select(func.count()).select_from(CourierWithdrawalRequest).where(
            CourierWithdrawalRequest.courier_id == courier.id
        )
    )
    assert asked == len({a.json()["id"] for a in answers}) == (1 if key else 2)
    db.refresh(wallet)
    assert float(wallet.available_balance) == 100 - 40 * asked


def test_the_first_explanation_of_a_failed_delivery_is_kept(db, run, client_as):  # noqa: F811
    from tests.test_delivery_stage2 import _verify_pickup

    r = run()
    _verify_pickup(db, r)
    rider = client_as(r.rider_user)
    url = f"/api/courier/deliveries/{r.delivery.id}"
    for step in ("start-dropoff", "arrive-at-customer"):
        assert rider.post(f"{url}/{step}", json={}).status_code == 200
    why = {"reason": "address_not_found", "note": "No house number"}
    assert rider.post(f"{url}/report-customer-unavailable", json=why).status_code == 200
    assert rider.post(f"{url}/fail-delivery", json={"reason": "address_not_found"}).status_code == 200
    db.refresh(r.delivery)
    assert (r.delivery.failure_reason, r.delivery.failure_note) == ("address_not_found", "No house number")


def test_part_delivered_and_part_back_at_the_shop_is_not_on_the_way(db):
    from types import SimpleNamespace

    from app.services.order_package_service import order_tracking_eta

    def package(vendor_status, delivery_status):
        return SimpleNamespace(vendor_status=vendor_status, delivery_status=delivery_status)

    order = SimpleNamespace(
        status="processing",
        packages=[package("delivered", "delivered"), package("out_for_delivery", "rescheduled")],
    )
    assert "way" not in (order_tracking_eta(order) or "")
