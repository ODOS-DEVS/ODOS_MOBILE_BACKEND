"""One named person pays withdrawals by hand, and every payment can be traced."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.models import NotificationEvent, PayoutSettings, SystemEventLog, User, UserRole, VendorWithdrawalRequest
from tests.test_delivery_stage1 import client_as, make_rider, rbac_admin  # noqa: F401
from tests.test_delivery_stage2 import PAYOUTS, _fund

SENDER = "/api/admin/payouts/sender"


@pytest.fixture
def boss(db):
    user = User(
        full_name="Ama Boss", email=f"boss-{uuid.uuid4().hex[:8]}@example.com",
        role=UserRole.ADMIN, admin_permission="super_admin",
    )
    db.add(user)
    db.flush()
    return user


@pytest.fixture
def payer(rbac_admin):  # noqa: F811
    user = rbac_admin(PAYOUTS)
    user.full_name = "Kojo Payer"
    return user


@pytest.fixture
def chosen(boss, payer, client_as):  # noqa: F811
    saved = client_as(boss).put(SENDER, json={"payer_id": str(payer.id), "number_ending": "05"})
    assert saved.status_code == 200, saved.text
    return payer


@pytest.fixture
def withdrawal(db, make_vendor_wallet):
    wallet = make_vendor_wallet(balance=0)
    wallet.pending_withdrawal_balance = wallet.lifetime_earnings = 40
    request = VendorWithdrawalRequest(
        wallet_id=wallet.id, vendor_user_id=wallet.vendor_user_id, status="pending", amount=40,
        payout_method_type="mobile_money", payout_account_name="Ama Shop", payout_account_number="0244123456",
    )
    db.add(request)
    db.flush()
    return request


def _paid(client, request, **extra):
    body = {"status": "paid", "confirm_manual_payout": True, "payout_reference": "MP778899", **extra}
    return client.patch(f"/api/admin/payouts/withdrawals/{request.id}", json=body)


def _row(client, request):
    items = client.get("/api/admin/payouts/withdrawals", params={"limit": 100}).json()["items"]
    return next(item for item in items if item["id"] == str(request.id))


def test_only_a_super_admin_chooses_who_pays(boss, payer, db, client_as, rbac_admin):  # noqa: F811
    assert client_as(payer).put(SENDER, json={"payer_id": str(payer.id), "number_ending": "05"}).status_code == 403
    client = client_as(boss)
    assert client.put(SENDER, json={"payer_id": str(payer.id), "number_ending": "0244123405"}).status_code == 422
    assert client.put(SENDER, json={"payer_id": str(payer.id), "number_ending": ""}).status_code == 422
    viewer = rbac_admin({"dashboard.view", "payouts.view"})
    assert client.put(SENDER, json={"payer_id": str(viewer.id), "number_ending": "05"}).status_code == 422

    saved = client.put(SENDER, json={"payer_id": str(payer.id), "number_ending": "05"}).json()
    assert saved["payer_name"] == "Kojo Payer" and saved["number_ending"] == "05" and saved["is_you"] is False
    assert str(payer.id) in {c["id"] for c in saved["candidates"]}
    assert str(viewer.id) not in {c["id"] for c in saved["candidates"]}
    log = db.scalar(select(SystemEventLog).where(SystemEventLog.action == "payouts.sender_change"))
    assert log is not None

    seen = client_as(payer).get(SENDER).json()
    assert seen["is_you"] is True and seen["can_edit"] is False and seen["candidates"] == []


def test_the_payer_pays_a_shop_and_it_can_be_traced(chosen, boss, withdrawal, db, client_as):  # noqa: F811
    client = client_as(boss)
    approved = client.patch(f"/api/admin/payouts/withdrawals/{withdrawal.id}", json={"status": "approved"})
    assert approved.status_code == 200 and approved.json()["you_pay"] is False
    told = db.scalars(select(NotificationEvent).where(NotificationEvent.user_id == chosen.id)).all()
    assert len(told) == 1 and "Ama Shop" in told[0].body
    refused = _paid(client, withdrawal)
    assert refused.status_code == 403 and "Kojo Payer" in refused.json()["detail"]

    client = client_as(chosen)
    row = _row(client, withdrawal)
    assert row["you_pay"] is True and row["payout_account_number"] == "0244123456"
    assert _paid(client, withdrawal, payout_reference=" ").status_code == 422
    db.refresh(withdrawal)
    assert withdrawal.status == "approved"
    done = _paid(client, withdrawal)
    assert done.status_code == 200, done.text
    assert done.json()["payout_reference"] == "MP778899" and done.json()["paid_from_ending"] == "05"
    note = db.scalars(select(NotificationEvent).where(NotificationEvent.user_id == withdrawal.vendor_user_id)).all()
    assert "MP778899" in note[-1].body


def test_who_only_approves_does_not_see_the_whole_number(withdrawal, client_as, rbac_admin):  # noqa: F811
    row = _row(client_as(rbac_admin({"dashboard.view", "payouts.view", "payouts.approve"})), withdrawal)
    assert row["payout_account_number"] is None and row["you_pay"] is False
    assert "0244" not in row["payout_account_number_masked"]


def test_withdrawals_do_not_wait_for_a_payer_who_has_left(chosen, boss, withdrawal, db, client_as):  # noqa: F811
    chosen.is_active = False
    db.flush()
    client = client_as(boss)
    assert client.get(SENDER).json()["payer_id"] is None
    assert _paid(client, withdrawal).status_code == 200
    db.refresh(withdrawal)
    assert withdrawal.paid_from_ending is None


def test_the_same_person_pays_riders(chosen, boss, make_rider, db, client_as):  # noqa: F811
    rider, courier = make_rider()
    _fund(db, courier, 50.0)
    asked = client_as(rider).post(
        "/api/courier/wallet/withdrawals", json={"amount": 30, "momo_number": "0244123456", "network": "mtn"}
    ).json()
    url = f"/api/admin/delivery/payouts/{asked['id']}"
    client = client_as(boss)
    assert client.post(f"{url}/approve").json()["you_pay"] is False
    assert client.post(f"{url}/mark-paid", json={"reference": "MP1234"}).status_code == 403
    paid = client_as(chosen).post(f"{url}/mark-paid", json={"reference": "MP1234"})
    assert paid.status_code == 200 and paid.json()["paid_from_ending"] == "05"


def test_a_colleague_pays_the_payer_themselves(chosen, boss, make_rider, db, client_as):  # noqa: F811
    _, courier = make_rider()
    courier.user_id = chosen.id
    _fund(db, courier, 50.0)
    from app.models import CourierWithdrawalRequest

    wallet = _fund(db, courier, 50.0)
    wallet.pending_withdrawal_balance = 20
    request = CourierWithdrawalRequest(
        wallet_id=wallet.id, courier_id=courier.id, status="approved", amount=20, payout_method_type="mobile_money",
        payout_account_name="Kojo", payout_account_number="0244123456", payout_provider_code="mtn",
    )
    db.add(request)
    db.flush()
    url = f"/api/admin/delivery/payouts/{request.id}/mark-paid"
    assert client_as(chosen).post(url, json={"reference": "MP1234"}).status_code == 403
    paid = client_as(boss).post(url, json={"reference": "MP1234"})
    assert paid.status_code == 200 and paid.json()["paid_from_ending"] is None


def test_choosing_nobody_lets_anyone_who_may_pay(chosen, boss, withdrawal, db, client_as):  # noqa: F811
    client = client_as(boss)
    assert client.put(SENDER, json={"payer_id": None, "number_ending": "05"}).json()["number_ending"] is None
    assert db.get(PayoutSettings, "default").number_ending is None
    assert _paid(client, withdrawal).status_code == 200
