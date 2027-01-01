"""The sign-up, log-in, reset and deletion forms, used badly and on purpose."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.controllers import auth_controller as auth
from app.core import rate_limit
from app.core.database import get_db
from app.core.security import create_access_token, hash_password
from app.main import app
from app.models import (
    OrderItem,
    Product,
    ProviderTeamMember,
    ReturnRequest,
    Store,
    User,
    UserAuthAccount,
    VendorApplication,
    VendorStatus,
)
from app.services import account_deletion_service

PASSWORD = "Tr!ckyMango7"


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setattr(rate_limit, "_memory_hits", {})
    monkeypatch.setattr(auth, "_login_attempt_state", {})
    app.dependency_overrides[get_db] = lambda: db
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.pop(get_db)


@pytest.fixture
def person(db, make_user):
    def _make(**fields) -> User:
        user = make_user(fields.pop("role", "customer"))
        for field, value in {"hashed_password": hash_password(PASSWORD), "is_verified": True, **fields}.items():
            setattr(user, field, value)
        db.flush()
        return user

    return _make


def signed_in(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(str(user.id), token_version=user.token_version or 0)}"}


def sign_up(client, **fields):
    body = {"full_name": "Ama Mensah", "email": f"{uuid.uuid4().hex[:10]}@example.com", "password": PASSWORD}
    return client.post("/api/auth/signup", json={**body, **fields})


def give_reset_code(db, user: User, code: str = "123456") -> None:
    user.password_reset_code_hash = auth._hash_email_verification_code(user.email, code)
    user.password_reset_expires_at = datetime.now(UTC) + timedelta(minutes=5)
    db.flush()


@pytest.mark.parametrize("fields", [{"full_name": 5}, {"phone_number": 1}, {"full_name": ["Ama"]}])
def test_the_wrong_kind_of_value_is_refused_not_a_crash(client, fields):
    assert sign_up(client, **fields).status_code == 422


@pytest.mark.parametrize("path", ["/api/auth/login", "/api/admin/auth/login"])
@pytest.mark.parametrize("body", [b"{", b"[" * 100_000], ids=["cut off", "nested"])
def test_a_login_that_is_not_json_is_refused_not_a_crash(client, path, body):
    answer = client.post(path, content=body, headers={"Content-Type": "application/json"})
    assert answer.status_code == 422


@pytest.mark.parametrize("name", ["http://evil.example", "Win at www.evil.example", "evil.com", "<b>Ama</b>"])
def test_a_name_cannot_carry_a_link_into_the_code_email(client, name):
    assert sign_up(client, full_name=name).status_code == 422


@pytest.mark.parametrize(
    ("typed", "kept"),
    [
        ("Kɔ̃fí  Ñúñez-Ọlá", "Kɔ̃fí Ñúñez-Ọlá"),
        ("J.K. O'Brien\n", "J.K. O'Brien"),
        ("Mr.Mensah Addo", "Mr.Mensah Addo"),
        ("Ama\r\nBcc: x\u202e", "Ama Bcc: x"),
    ],
)
def test_real_names_are_kept_and_hidden_characters_are_not(client, typed, kept):
    answer = sign_up(client, full_name=typed)
    assert answer.status_code == 201
    assert answer.json()["full_name"] == kept


def test_a_reason_is_a_plain_sentence(client):
    refused = sign_up(client, full_name="evil.com").json()
    assert refused["detail"] == refused["errors"][0]["msg"] == "A name can't contain a web address."


def test_sign_up_ignores_what_only_odos_decides(client):
    answer = sign_up(client, role="admin", is_verified=True, vendor_status="approved", admin_permission="super_admin")
    body = answer.json()
    assert (body["role"], body["is_verified"], body["vendor_status"]) == ("customer", False, "none")


def test_a_phone_number_is_kept_one_way_however_it_is_typed(client):
    assert sign_up(client, phone_number="+233 24 555 0101").json()["phone_number"] == "0245550101"
    assert sign_up(client, phone_number="+233 (0) 24 555 0107").json()["phone_number"] == "0245550107"
    assert sign_up(client, phone_number="abc").status_code == 422


def test_an_unproven_number_does_not_keep_its_owner_out(client, db, person):
    squatter = person(phone_number="0245550102", phone_verified=False)
    owner = person()
    answer = sign_up(client, phone_number="0245550102")
    assert answer.status_code == 201 and answer.json()["phone_number"] is None

    owner.phone_verification_phone = "0245550102"
    owner.phone_verification_code_hash = auth._hash_phone_verification_code("0245550102", "123456")
    owner.phone_verification_expires_at = datetime.now(UTC) + timedelta(minutes=5)
    db.flush()
    answer = client.post(
        "/api/auth/phone/verify", json={"phone_number": "0245550102", "code": "123456"}, headers=signed_in(owner)
    )
    assert answer.status_code == 200 and answer.json()["phone_verified"] is True
    db.refresh(squatter)
    assert squatter.phone_number is None


def test_a_proven_number_stays_with_its_owner(client, person):
    person(phone_number="0245550103", phone_verified=True)
    assert sign_up(client, phone_number="+233245550103").status_code == 409


def test_codes_are_only_texted_to_ghana_mobiles(client, person):
    user = person()
    for number in ("0000000000", "0302123456", "٠٢٤١٢٣٤٥٦٧"):
        answer = client.post("/api/auth/phone/send-code", json={"phone_number": number}, headers=signed_in(user))
        assert answer.status_code == 422, number


def test_one_number_has_one_text_limit_however_it_is_written(client, person):
    written = ("0245550104", "+233245550104", "024 555 0104", "233245550104", "245550104")
    for number in written:
        client.post("/api/auth/phone/send-code", json={"phone_number": number}, headers=signed_in(person()))
    answer = client.post(
        "/api/auth/phone/send-code", json={"phone_number": "024-555-0104"}, headers=signed_in(person())
    )
    assert answer.status_code == 429


def test_a_reset_says_the_same_with_or_without_an_account(client, db, person, monkeypatch):
    def mail_is_down(**_):
        raise OSError("mail is down")

    monkeypatch.setattr(auth, "send_password_reset_code", mail_is_down)
    known, unknown = person().email, "nobody-here@example.com"
    for path, extra in (("forgot-password", {}), ("verify-reset-code", {"code": "000000"})):
        answers = [client.post(f"/api/auth/{path}", json={"email": email, **extra}) for email in (known, unknown)]
        assert answers[0].status_code == answers[1].status_code, path
        assert answers[0].json() == answers[1].json(), path


def test_a_login_without_an_account_costs_the_same_check(client, monkeypatch):
    checked = []
    monkeypatch.setattr(auth, "verify_password", lambda *a: checked.append(a) or False)
    client.post("/api/auth/login", json={"email": "nobody-here@example.com", "password": "x"})
    assert len(checked) == 1


def test_a_reset_by_email_also_confirms_the_email(client, db, person):
    user = person(is_verified=False, email_verification_required=True)
    give_reset_code(db, user)
    token = client.post("/api/auth/verify-reset-code", json={"email": user.email, "code": "123456"}).json()
    client.post(
        "/api/auth/reset-password",
        json={"email": user.email, "reset_token": token["reset_token"], "new_password": "An0ther!Mango"},
    )
    answer = client.post("/api/auth/login", json={"email": user.email, "password": "An0ther!Mango"})
    assert answer.status_code == 200


def test_a_reset_ends_a_lock_someone_else_caused(client, db, person):
    user = person()
    wrong = [client.post("/api/auth/login", json={"email": user.email, "password": "nope"}).status_code for _ in range(6)]
    assert wrong == [401] * 5 + [429]
    give_reset_code(db, user)
    token = client.post("/api/auth/verify-reset-code", json={"email": user.email, "code": "123456"}).json()["reset_token"]
    fresh = {"email": user.email, "reset_token": token, "new_password": "An0ther!Mango"}
    assert client.post("/api/auth/reset-password", json=fresh).status_code == 200
    assert client.post("/api/auth/login", json={"email": user.email, "password": "An0ther!Mango"}).status_code == 200


def test_a_blocked_account_cannot_reset_its_password(client, db, person):
    user = person(is_active=False)
    give_reset_code(db, user)
    answer = client.post("/api/auth/verify-reset-code", json={"email": user.email, "code": "123456"})
    assert answer.status_code == 400


def test_a_social_login_needs_a_confirmed_address(db, person, monkeypatch):
    victim = person()
    claims = {"sub": uuid.uuid4().hex, "email": victim.email, "email_verified": False}
    monkeypatch.setattr(auth, "verify_apple_identity_token", lambda _: claims)
    monkeypatch.setattr(auth, "verify_google_identity_token", lambda _: {**claims, "email": "new-one@example.com"})
    with pytest.raises(HTTPException) as apple:
        auth.apple_auth_user(db, auth.AppleAuthRequest(identity_token="t"))
    with pytest.raises(HTTPException) as google:
        auth.google_auth_user(db, auth.GoogleAuthRequest(id_token="t"))
    assert (apple.value.status_code, google.value.status_code) == (400, 400)
    assert not db.scalar(select(UserAuthAccount.id).where(UserAuthAccount.user_id == victim.id))


def test_a_profile_takes_a_real_birthday_and_leaves_out_nothing_it_needs(client, person):
    user = person()
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    for born in (tomorrow, "0001-01-01"):
        answer = client.patch("/api/auth/me", json={"date_of_birth": born}, headers=signed_in(user))
        assert answer.status_code == 422
    answer = client.patch(
        "/api/auth/me", json={"full_name": None, "allow_notifications": None, "city": "Tema"}, headers=signed_in(user)
    )
    assert answer.status_code == 200
    assert (answer.json()["full_name"], answer.json()["city"]) == ("Test Person", "Tema")


def test_deleting_an_account_is_no_place_to_guess_its_password(client, person):
    user = person()
    tries = [
        client.request("DELETE", "/api/account", json={"password": f"guess {n}"}, headers=signed_in(user)).status_code
        for n in range(6)
    ]
    assert tries == [401] * 5 + [429]


@pytest.fixture
def seller(db, person):
    user = person(role="vendor", vendor_status=VendorStatus.APPROVED)
    store = Store(
        id=f"s-{uuid.uuid4().hex[:8]}", slug=f"s-{uuid.uuid4().hex[:8]}", title="Ama Shop", image_key="qa", vendor_user_id=user.id,
        status="active",
    )
    application = VendorApplication(
        user_id=user.id, status=VendorStatus.APPROVED, business_name="Ama", business_category="Fashion",
        business_description="Clothes for everyone", phone_number="0245550105", region="Greater Accra",
        city="Accra", store_name="Ama Shop", ghana_card_number="GHA-123456789-0",
    )
    db.add_all([store, application])
    db.flush()
    return user, store, application


def test_a_seller_who_leaves_takes_the_shop_and_the_card_number_along(client, db, seller, monkeypatch):
    user, store, application = seller
    store.phone, store.email, store.address, store.latitude = "0245550105", "ama@example.com", "12 Home Street", 5.6
    store.business_certificate_key = application.business_certificate_key = "s3:vendors/certificates/x/card.pdf"
    helper = ProviderTeamMember(store_id=store.id, full_name="Esi", phone_number="0245550106", email="esi@example.com")
    db.add(helper)
    db.flush()
    destroyed = []
    monkeypatch.setattr(account_deletion_service, "remove_private_document", destroyed.append)
    answer = client.request("DELETE", "/api/account", json={"password": PASSWORD}, headers=signed_in(user))
    assert answer.status_code == 204
    db.refresh(store)
    db.refresh(application)
    assert store.status == "deleted" and store.deleted_at
    assert (application.ghana_card_number, application.phone_number) == (None, "deleted")
    db.refresh(helper)
    assert (store.phone, store.email, store.address, store.latitude, store.business_certificate_key) == (None,) * 5
    assert (helper.phone_number, helper.email) == (None, None)
    assert destroyed == ["s3:vendors/certificates/x/card.pdf"]


def test_an_open_return_holds_both_sides(client, db, person, make_order, seller):
    user, _, _ = seller
    shopper = person()
    order = make_order(user=shopper)
    order.status = "delivered"
    product = Product(id=f"p-{uuid.uuid4().hex[:8]}", title="Basket", price=10, image_key="qa", vendor_user_id=user.id)
    db.add(product)
    db.flush()
    item = OrderItem(
        order_id=order.id, product_id=product.id, title="Basket", quantity=1, unit_price=10, line_total=10,
        vendor_user_id=user.id,
    )
    db.add(item)
    db.flush()
    db.add(ReturnRequest(
        order_id=order.id, order_item_id=item.id, user_id=shopper.id, request_type="return",
        status="approved", reason="Broken",
    ))
    db.flush()
    for who in (shopper, user):
        answer = client.get("/api/account/deletion-eligibility", headers=signed_in(who)).json()
        assert not answer["can_delete"] and "return" in answer["blockers"][0]


APPLICATION = {
    "business_name": "Ama Shop", "business_description": "Clothes for everyone in Accra", "phone_number": "0245550106",
    "region": "Greater Accra", "city": "Accra", "store_name": "Ama Shop", "business_category": "fashion",
}


def test_a_suspended_seller_cannot_apply_their_way_out(client, db, person):
    user = person(role="vendor", vendor_status=VendorStatus.SUSPENDED)
    answer = client.post("/api/vendor/applications", data=APPLICATION, headers=signed_in(user))
    assert answer.status_code == 403
    db.refresh(user)
    assert user.vendor_status == VendorStatus.SUSPENDED


@pytest.mark.parametrize(
    "fields",
    [
        {"store_name": "    "},
        {"phone_number": "abcdefgh"},
        {"store_latitude": "999", "store_longitude": "1"},
        {"store_website_url": "javascript:alert(1)"},
        {"store_whatsapp_url": " DATA:text/html,x"},
    ],
)
def test_an_application_with_nonsense_in_it_is_refused(client, person, fields):
    answer = client.post("/api/vendor/applications", data={**APPLICATION, **fields}, headers=signed_in(person()))
    assert answer.status_code == 422


def test_an_ordinary_application_goes_through(client, person):
    links = {"store_instagram_url": "@amashop", "store_website_url": "https://ama.example", "store_tiktok_url": "tiktok.com/@ama"}
    answer = client.post(
        "/api/vendor/applications",
        data={**APPLICATION, **links, "phone_number": "+233 24 555 0106"},
        headers=signed_in(person()),
    )
    assert answer.status_code == 201
    assert answer.json()["phone_number"] == "0245550106"
