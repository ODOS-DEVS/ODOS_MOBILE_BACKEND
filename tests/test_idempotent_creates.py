"""A5-R6 / UX-015: a retried create with the same Idempotency-Key returns the first record."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core import idempotency
from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models import Store


class _FakeRedis:
    def __init__(self):
        self.data = {}

    def set(self, name, value, nx=False, ex=None):
        if nx and name in self.data:
            return False
        self.data[name] = value
        return True

    def get(self, name):
        return self.data.get(name)

    def delete(self, name):
        self.data.pop(name, None)


@pytest.fixture
def redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(idempotency, "get_redis", lambda: fake)
    return fake


@pytest.fixture
def seller(db, make_user):
    seller = make_user("vendor")
    store = Store(id=f"st-{seller.id}", slug=f"st-{seller.id}", title="QA", image_key="qa", vendor_user_id=seller.id)
    store.offerings = ["services"]
    db.add(store)
    db.flush()
    return seller


@pytest.fixture
def client(db, seller):
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: seller
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_first_request_creates_and_a_repeat_gets_the_same_record(redis):
    assert idempotency.claim("vendor-product", "u1", "k1") is None
    idempotency.remember("vendor-product", "u1", "k1", "prod-1")
    assert idempotency.claim("vendor-product", "u1", "k1") == "prod-1"


def test_a_repeat_while_the_first_is_saving_is_refused(redis):
    assert idempotency.claim("vendor-product", "u1", "k2") is None
    with pytest.raises(HTTPException) as caught:
        idempotency.claim("vendor-product", "u1", "k2")
    assert caught.value.status_code == 409


def test_a_failed_create_frees_the_key(redis):
    assert idempotency.claim("vendor-service", "u1", "k3") is None
    idempotency.release("vendor-service", "u1", "k3")
    assert idempotency.claim("vendor-service", "u1", "k3") is None


def test_keys_are_per_user_and_optional(redis):
    idempotency.claim("vendor-product", "u1", "k4")
    idempotency.remember("vendor-product", "u1", "k4", "prod-9")
    assert idempotency.claim("vendor-product", "u2", "k4") is None
    assert idempotency.claim("vendor-product", "u1", None) is None
    assert idempotency.claim("vendor-product", "u1", "  ") is None


def test_without_redis_the_header_is_ignored(monkeypatch):
    monkeypatch.setattr(idempotency, "get_redis", lambda: None)
    assert idempotency.claim("vendor-product", "u1", "k5") is None


def test_the_routes_use_it():
    import inspect

    from app.routes import services, vendor

    assert "idempotency.claim" in inspect.getsource(vendor.add_vendor_product)
    assert "idempotency.claim" in inspect.getsource(services.post_service)


def test_a_repeat_of_a_small_create_adds_nothing(redis, db, seller, client):
    """A team member, whose first answer was lost on the way back."""
    asked = {"full_name": "Yaw Mensah"}
    key = {"Idempotency-Key": "k6"}
    first = client.post("/api/vendor/services/team/members", json=asked, headers=key)
    again = client.post("/api/vendor/services/team/members", json=asked, headers=key)
    assert (first.status_code, again.status_code) == (201, 201), again.text
    assert first.json()["id"] == again.json()["id"]
    assert len(client.get("/api/vendor/services/team/members").json()) == 1

    client.delete(f"/api/vendor/services/team/members/{first.json()['id']}")
    assert client.post("/api/vendor/services/team/members", json=asked, headers=key).json()["id"] != first.json()["id"]


def test_the_provider_reads_why_a_listing_was_sent_back(db, seller, client):
    from app.controllers.admin.services import set_service_admin_status

    made = client.post("/api/vendor/services", json={"title": "Wedding gown", "pricing_model": "quote", "booking_type": "quote"})
    assert made.status_code == 201, made.text
    listing = made.json()["id"]
    set_service_admin_status(db, listing, "rejected", reason="Say which cloth you use.")
    assert client.get(f"/api/vendor/services/{listing}").json()["rejection_reason"] == "Say which cloth you use."


def test_a_repeated_voucher_is_the_same_voucher(redis, db, seller, client):
    """It used to answer that the code was taken, so the seller made a second one."""
    seller.vendor_status = "approved"
    asked = {"code": "QAKEEP10", "title": "10% off", "discount_type": "percent", "discount_value": 10}
    key = {"Idempotency-Key": "k7"}
    first = client.post("/api/vendor/vouchers", json=asked, headers=key)
    again = client.post("/api/vendor/vouchers", json=asked, headers=key)
    assert (first.status_code, again.status_code) == (201, 201), again.text
    assert first.json()["id"] == again.json()["id"]
    assert client.post("/api/vendor/vouchers", json=asked).status_code == 400


def test_a_repeated_withdrawal_takes_the_money_once(redis, db, seller, client):
    from app.models import VendorWallet

    db.get(Store, f"st-{seller.id}").verification_status = "verified"
    seller.vendor_status = "approved"
    db.add(VendorWallet(
        vendor_user_id=seller.id, available_balance=500, payout_method_type="momo",
        payout_account_name="QA", payout_account_number="0240000000", paystack_recipient_code="RCP_qa",
    ))
    db.flush()
    key = {"Idempotency-Key": "k8"}
    first = client.post("/api/vendor/wallet/withdrawals", json={"amount": 100}, headers=key)
    again = client.post("/api/vendor/wallet/withdrawals", json={"amount": 100}, headers=key)
    assert (first.status_code, again.status_code) == (201, 201), first.text + again.text
    assert first.json()["id"] == again.json()["id"]
    wallet = client.get("/api/vendor/wallet").json()
    assert len(wallet["withdrawal_requests"]) == 1
    assert wallet["available_balance"] == 400


def test_a_product_waits_once_for_any_flash_sale(db, seller, client):
    from app.models import Product

    seller.vendor_status = "approved"
    db.get(Store, f"st-{seller.id}").verification_status = "verified"
    product = Product(id=f"qa-{seller.id}", title="Lamp", price=200, image_key="qa", stock=5, status="active",
                      is_active=True, store_id=f"st-{seller.id}")
    db.add(product)
    db.flush()
    asked = {"product_id": product.id, "proposed_price": 150}
    first = client.post("/api/vendor/flash-sale-nominations", json=asked)
    assert first.status_code == 201, first.text
    assert client.post("/api/vendor/flash-sale-nominations", json=asked).status_code == 409
