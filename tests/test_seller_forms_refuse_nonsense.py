"""What a seller types is saved whole, or refused with a reason. Never half of each."""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.controllers import vendor_controller
from app.core import idempotency
from app.core.auth import get_current_user
from app.core.database import get_db
from app.main import app
from app.models import Store, User, UserRole
from app.models.catalog import Product
from app.models.user import VendorStatus
from app.schemas.vendor import VendorProductUpdate

HOURS = {"monday": {"open": "09:00", "close": "17:00", "closed": False}, "sunday": {"closed": True}}


@pytest.fixture
def seller(db) -> User:
    seller = User(
        full_name="QA Seller",
        email=f"qa-{uuid.uuid4().hex[:10]}@example.com",
        role=UserRole.VENDOR,
        vendor_status=VendorStatus.APPROVED,
    )
    db.add(seller)
    db.flush()
    slug = f"qa-{uuid.uuid4().hex[:12]}"
    db.add(
        Store(
            id=slug,
            slug=slug,
            title="QA",
            image_key="qa",
            image_url="https://res.cloudinary.com/odos/image/upload/v1/logo.jpg",
            phone="old odd number",
            vendor_user_id=seller.id,
        )
    )
    db.flush()
    return seller


@pytest.fixture
def client(db, seller):
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: seller
    yield TestClient(app)
    app.dependency_overrides.clear()


def _save_shop(client, **changes):
    form = {
        "name": "Kente House",
        "description": "Woven cloth from Bonwire",
        "category": "Fashion",
        "region": "Ashanti",
        "city": "Kumasi",
        **changes,
    }
    return client.patch("/api/vendor/store", data=form)


@pytest.mark.parametrize(
    "wrong",
    [
        {"name": "    "},
        {"description": " " * 20},
        {"city": "   "},
        {"region": "   "},
        {"phone": "call me"},
        {"phone": "0" * 25},
        {"phone": "024 123 4567 / 020 987 6543"},
        {"email": "kofi at shop"},
        {"latitude": "999", "longitude": "5"},
        {"latitude": "5.6"},
        {"business_hours": '{"someday": {"closed": true}}'},
        {"business_hours": '{"monday": {"open": "25:00", "close": "x"}}'},
        {"business_hours": '{"monday": 5}'},
        {"business_hours": "[1]"},
    ],
)
def test_a_shop_is_not_saved_with_details_nobody_can_use(client, db, seller, wrong):
    answer = _save_shop(client, **wrong)
    assert answer.status_code in (400, 422), answer.text
    db.expire_all()
    assert vendor_controller.get_vendor_store(db, seller).title == "QA"


def test_a_shop_keeps_an_old_value_it_did_not_touch(client):
    answer = _save_shop(client, phone="old odd number")
    assert answer.status_code == 200, answer.text


@pytest.mark.parametrize("phone", ["0302 123456", "+44 20 7946 0958"])
def test_a_landline_or_a_number_abroad_is_fine(client, phone):
    answer = _save_shop(client, phone=phone)
    assert answer.status_code == 200, answer.text


def test_real_details_are_saved(client):
    answer = _save_shop(
        client,
        name="  Kente House ",
        phone="024 123 4567",
        email="hello@example.com",
        latitude="6.68",
        longitude="-1.62",
        business_hours=json.dumps(HOURS),
    )
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert (body["name"], body["business_hours"], body["latitude"]) == ("Kente House", HOURS, 6.68)


def test_the_old_logo_stays_when_the_new_one_does_not_arrive(client, monkeypatch):
    gone: list[str] = []

    async def refuse(*_args, **_kwargs):
        raise HTTPException(status_code=502, detail="We couldn't store that file right now.")

    monkeypatch.setattr(vendor_controller, "remove_media_file", gone.append)
    monkeypatch.setattr(vendor_controller, "save_image_upload", refuse)
    form = {
        "name": "Kente House",
        "description": "Woven cloth from Bonwire",
        "category": "Fashion",
        "region": "Ashanti",
        "city": "Kumasi",
    }
    answer = client.patch(
        "/api/vendor/store", data=form, files={"logo_image": ("a.png", b"x", "image/png")}
    )
    assert answer.status_code == 502
    assert gone == []


# --- Products -----------------------------------------------------------------


@pytest.fixture
def product(db, seller) -> Product:
    product = Product(
        id=f"qa-{uuid.uuid4().hex[:12]}",
        title="Kente scarf",
        category="Not a real category",
        subcategory="Scarves",
        price=100,
        image_key="qa",
        stock=3,
        status="active",
        color_options=["Black"],
        size_options=["M"],
        specifications=["Cotton"],
        is_negotiable=True,
        min_acceptable_price=80,
        negotiation_max_quantity=4,
        negotiation_note="Ask me",
        store_id=vendor_controller.get_vendor_store(db, seller).id,
        vendor_user_id=seller.id,
    )
    db.add(product)
    db.flush()
    return product


@pytest.mark.parametrize("stock", [1_000_000, 99_999_999_999])
def test_a_stock_count_no_shop_could_have_is_refused(client, product, stock):
    path = f"/api/vendor/products/{product.id}"
    assert client.patch(f"{path}/stock", json={"stock": stock}).status_code == 422
    assert client.patch(path, data={"stock": stock}).status_code == 422
    assert client.patch("/api/vendor/products/bulk", json={"product_ids": [product.id], "stock": stock}).status_code == 422


def test_a_count_does_not_undo_a_sale_the_seller_has_not_seen(client, db, product):
    path = f"/api/vendor/products/{product.id}"
    product.stock = 4  # The seller's page still says 10.
    db.flush()
    for refused in (
        client.patch(f"{path}/stock", json={"stock": 9, "stock_was": 10}),
        client.patch(path, data={"stock": 9, "stock_was": 10, "price": 50}),
    ):
        assert refused.status_code == 409
        assert "changed to 4" in refused.json()["detail"]
        db.refresh(product)
        assert product.stock == 4 and float(product.price) != 50
    assert client.patch(f"{path}/stock", json={"stock": 3, "stock_was": 4}).json()["stock"] == 3
    assert client.patch(path, data={"stock": 2, "stock_was": 3}).json()["stock"] == 2
    # The website and older apps don't say what they saw.
    assert client.patch(f"{path}/stock", json={"stock": 7}).json()["stock"] == 7


def test_a_product_that_is_gone_is_said_to_be_gone(client):
    answer = client.patch("/api/vendor/products/gone/stock", json={"stock": 7})
    assert (answer.status_code, answer.json()["detail"]) == (404, "This product is no longer in your shop.")


def test_a_blank_field_empties_nothing(client, product):
    answer = client.patch(f"/api/vendor/products/{product.id}", data={"color_options": "", "negotiation_note": "", "price": "90"})
    assert answer.status_code == 200, answer.text
    assert (answer.json()["color_options"], answer.json()["negotiation_note"]) == (["Black"], "Ask me")


def test_a_seller_can_empty_a_field_by_name(db, seller, product):
    fields = ["color_options", "specifications", "negotiation_note", "min_acceptable_price", "subcategory", "title"]
    saved = asyncio.run(
        vendor_controller.update_vendor_product(
            db, seller, product.id, VendorProductUpdate(price=90), clear=fields
        )
    )
    assert saved.color_options is None and saved.specifications is None and saved.subcategory is None
    assert saved.negotiation_note is None and saved.min_acceptable_price is None
    # Not named, or not a field that may be empty.
    assert (saved.size_options, saved.negotiation_max_quantity, saved.name) == (["M"], 4, "Kente scarf")


def test_a_refused_product_can_be_sent_again(client, monkeypatch):
    """The failure itself is reported, and the retry key is let go."""
    released: list[tuple] = []
    monkeypatch.setattr(idempotency, "release", lambda *args: released.append(args))
    form = {"name": "a\0b", "description": "x", "category": "Bags", "price": "5", "stock": "1"}
    answer = client.post("/api/vendor/products", data=form, headers={"Idempotency-Key": "k1"})
    assert answer.status_code == 400, answer.text
    assert released and released[0][2] == "k1"
