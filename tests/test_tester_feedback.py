"""What people testing the staging build could not do, through the real endpoints."""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.auth import get_current_user, get_optional_current_user
from app.core.config import settings
from app.core.database import get_db
from app.models import FlashSaleNomination, Product, Store, User, UserRole, VendorStatus
from app.models.wallet import VendorWithdrawalRequest
from app.services.paystack_service import TransferOutcomeUnknown


@pytest.fixture
def client_as(db):
    from app.main import app

    def _client(user: User) -> TestClient:
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_optional_current_user] = lambda: user
        return TestClient(app)

    yield _client
    for dep in (get_db, get_current_user, get_optional_current_user):
        app.dependency_overrides.pop(dep, None)


@pytest.fixture
def make_admin(db):
    def _make() -> User:
        user = User(
            full_name="Desk Admin",
            email=f"desk-{uuid.uuid4().hex[:10]}@example.com",
            role=UserRole.ADMIN,
            admin_permission="super_admin",
        )
        db.add(user)
        db.flush()
        return user

    return _make


@pytest.fixture
def product(db, make_user):
    vendor = make_user("vendor")
    vendor.vendor_status = VendorStatus.APPROVED
    key = uuid.uuid4().hex[:10]
    store = Store(
        id=f"st_{key}", slug=f"s-{key}", title="Test Shop", image_key="k.jpg",
        vendor_user_id=vendor.id, status="active",
    )
    db.add(store)
    db.flush()
    row = Product(
        id=f"p_{key}", title="Kente cloth", price=50, stock=1, image_key="k.jpg", section="new",
        status="active", is_active=True, store_id=store.id, vendor_user_id=vendor.id,
    )
    db.add(row)
    db.flush()
    row.vendor = vendor
    return row


def test_a_sold_out_product_is_on_sale_again_after_restocking(db, client_as, product):
    client = client_as(product.vendor)
    url = f"/api/vendor/products/{product.id}/stock"

    sold_out = client.patch(url, json={"stock": 0})
    assert sold_out.status_code == 200, sold_out.text
    assert sold_out.json()["status"] == "out_of_stock"

    restocked = client.patch(url, json={"stock": 8})
    assert restocked.status_code == 200, restocked.text
    assert restocked.json()["status"] == "active"
    db.refresh(product)
    assert product.is_active is True


def test_restocking_does_not_undo_a_moderators_hide(db, client_as, product):
    product.status, product.is_active, product.hidden_by = "hidden", False, "admin"
    db.flush()
    client = client_as(product.vendor)
    for stock in (0, 8):
        response = client.patch(f"/api/vendor/products/{product.id}/stock", json={"stock": stock})
        assert response.json()["status"] == "hidden"


def test_every_admin_reply_reads_as_odos(client_as, make_admin, make_user):
    shopper = make_user()
    first, second = make_admin(), make_admin()
    opened = client_as(shopper).post("/api/chat/threads/support", json={"subject": "Help"})
    assert opened.status_code == 201, opened.text
    url = f"/api/chat/threads/{opened.json()['id']}/messages"
    assert client_as(shopper).post(url, data={"body": "Where is my order?"}).status_code == 201

    for admin, words in ((first, "Looking now."), (second, "It ships today.")):
        reply = client_as(admin).post(url, data={"body": words})
        assert reply.status_code == 201, reply.text

    roles = [row["sender_role"] for row in client_as(shopper).get(url).json()]
    assert roles == ["customer", "admin", "admin"]


def test_pending_flash_sale_requests_can_be_found_and_counted(db, client_as, make_admin, product):
    client = client_as(make_admin())
    count = lambda: client.get("/api/admin/dashboard").json()["stats"][  # noqa: E731
        "pending_flash_sale_nominations"
    ]
    before = count()
    rows = [
        FlashSaleNomination(
            product_id=product.id, vendor_user_id=product.vendor.id, proposed_price=30, status=status
        )
        for status in ("pending", "rejected")
    ]
    db.add_all(rows)
    db.flush()

    assert count() == before + 1
    listed = client.get("/api/admin/flash-sale-nominations", params={"status": "pending", "limit": 100})
    ids = {item["id"] for item in listed.json()["items"]}
    assert str(rows[0].id) in ids and str(rows[1].id) not in ids


def test_a_payout_is_never_marked_paid_unless_money_was_sent(
    db, client_as, make_admin, make_vendor_wallet, monkeypatch
):
    monkeypatch.setattr(settings, "paystack_payouts_enabled", False)
    wallet = make_vendor_wallet(balance=0)
    wallet.pending_withdrawal_balance = 40
    wallet.lifetime_earnings = 40
    request = VendorWithdrawalRequest(
        wallet_id=wallet.id, vendor_user_id=wallet.vendor_user_id, status="approved", amount=40,
        payout_method_type="mobile_money", payout_account_name="Ama", payout_account_number="0240000000",
    )
    db.add(request)
    db.flush()
    client = client_as(make_admin())
    url = f"/api/admin/payouts/withdrawals/{request.id}"

    refused = client.patch(url, json={"status": "paid"})
    assert refused.status_code == 409
    db.refresh(request)
    assert request.status == "approved" and wallet.total_withdrawn == 0

    confirmed = client.patch(url, json={"status": "paid", "confirm_manual_payout": True, "payout_reference": "MP0001"})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["status"] == "paid"
    db.refresh(wallet)
    assert wallet.total_withdrawn == 40 and wallet.pending_withdrawal_balance == 0


@pytest.fixture
def payout(db, make_admin, make_vendor_wallet, client_as, monkeypatch):
    """An approved 40.00 payout on a live Paystack, and how to decide on it."""
    monkeypatch.setattr(settings, "paystack_payouts_enabled", True)
    monkeypatch.setattr(settings, "paystack_secret_key", "sk_live_x")
    monkeypatch.setattr(settings, "paystack_public_key", "pk_live_x")
    wallet = make_vendor_wallet(balance=0)
    wallet.pending_withdrawal_balance = wallet.lifetime_earnings = 40
    request = VendorWithdrawalRequest(
        wallet_id=wallet.id, vendor_user_id=wallet.vendor_user_id, status="approved", amount=40,
        payout_method_type="mobile_money", payout_account_name="Ama",
        payout_account_number="0240000000", paystack_recipient_code="RCP_x",
    )
    db.add(request)
    db.flush()
    client = client_as(make_admin())

    def decide(status: str, **extra):
        response = client.patch(
            f"/api/admin/payouts/withdrawals/{request.id}", json={"status": status, **extra}
        )
        db.refresh(request)
        db.refresh(wallet)
        return response

    return request, wallet, decide


def _paystack_answers(monkeypatch, answer):
    sent = []

    def _transfer(**kwargs):
        sent.append(kwargs["reference"])
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr("app.controllers.wallet_controller.initiate_transfer", _transfer)
    return sent


def test_a_test_key_never_counts_as_a_payout(payout, monkeypatch):
    request, wallet, decide = payout
    monkeypatch.setattr(settings, "paystack_secret_key", "sk_test_x")
    sent = _paystack_answers(monkeypatch, {"status": "success"})
    assert decide("paid").status_code == 409
    assert sent == [] and request.status == "approved" and wallet.total_withdrawn == 0


def test_a_payout_on_its_way_cannot_be_sent_or_rejected_again(payout, monkeypatch):
    request, wallet, decide = payout
    sent = _paystack_answers(monkeypatch, {"status": "pending", "id": 1, "transfer_code": "T"})
    assert decide("paid").status_code == 200
    assert request.status == "processing"
    assert decide("paid").status_code == 409
    assert decide("rejected").status_code == 409
    assert len(sent) == 1 and wallet.available_balance == 0


def test_a_payout_with_no_answer_keeps_its_reference(payout, monkeypatch):
    request, wallet, decide = payout
    sent = _paystack_answers(monkeypatch, TransferOutcomeUnknown())
    assert decide("paid").status_code == 504
    assert request.status == "processing" and request.paystack_transfer_reference == sent[0]
    assert decide("paid").status_code == 409
    assert len(sent) == 1
    assert decide("paid", confirm_manual_payout=True, payout_reference="MP0001").status_code == 200
    assert wallet.total_withdrawn == 40


def test_a_refused_payout_can_be_tried_again(payout, monkeypatch):
    request, wallet, decide = payout
    _paystack_answers(monkeypatch, HTTPException(status_code=502, detail="Balance is not enough"))
    assert decide("paid").status_code == 502
    assert request.status == "approved" and request.paystack_transfer_reference is None
    _paystack_answers(monkeypatch, {"status": "success", "id": 2})
    assert decide("paid").status_code == 200
    assert request.status == "paid" and wallet.total_withdrawn == 40


def test_a_payout_above_earnings_is_stopped_before_it_is_sent(payout, db, monkeypatch):
    request, wallet, decide = payout
    wallet.lifetime_earnings = 10
    db.flush()
    sent = _paystack_answers(monkeypatch, {"status": "success"})
    assert decide("paid").status_code == 400
    assert sent == [] and request.status == "approved"


def test_an_older_app_can_still_save_the_profile_with_a_photo_picked(db, make_user):
    from app.controllers.auth_controller import update_user_profile
    from app.schemas.user import UserUpdate

    user = make_user()
    update_user_profile(db, user, UserUpdate(avatar_url="file:///var/mobile/photo.jpg", city="Tema"))
    assert user.avatar_url is None and user.city == "Tema"
