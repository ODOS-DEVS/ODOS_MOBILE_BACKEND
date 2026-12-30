"""What the server does with input meant to hurt it, or that gives someone away."""

from __future__ import annotations

import importlib
import io
import pkgutil
import uuid
import zlib

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import BaseModel, ValidationError

from app import schemas
from app.core.auth import get_current_user, get_optional_current_user
from app.core.database import get_db
from app.core.security import create_access_token
from app.main import app
from app.middleware import body_limit
from app.models import Product, Store, User, Voucher
from app.services.image_privacy import without_hidden_details

GPS = 0x8825
ORIENTATION = 0x0112


@pytest.fixture
def client():
    return TestClient(app)


# --- Bodies too big to read -------------------------------------------------


def test_a_huge_body_is_refused_before_it_is_read(client, monkeypatch):
    monkeypatch.setattr(body_limit, "MAX_BODY_BYTES", 1000)
    answer = client.post("/api/auth/login", json={"email": "a@b.co", "password": "x", "more": "a" * 2000})
    assert answer.status_code == 413
    assert "too much" in answer.json()["detail"]


def test_a_body_that_hides_its_size_is_cut_off(client, monkeypatch):
    monkeypatch.setattr(body_limit, "MAX_BODY_BYTES", 1000)
    answer = client.post(
        "/api/auth/login",
        content=(b"a" * 400 for _ in range(10)),
        headers={"Content-Type": "application/json"},
    )
    assert answer.status_code == 413


def test_only_someone_logged_in_may_send_files(client, monkeypatch):
    monkeypatch.setattr(body_limit, "MAX_BODY_BYTES", 1000)
    photo = {"photo": ("a.png", b"a" * 5000, "image/png")}
    for headers in ({}, {"Authorization": "Bearer made-up"}):
        assert client.put("/api/auth/me/photo", files=photo, headers=headers).status_code == 413
    signed = {"Authorization": f"Bearer {create_access_token(str(uuid.uuid4()))}"}
    app.dependency_overrides[get_db] = lambda: None
    app.dependency_overrides[get_current_user] = _nobody
    try:
        assert client.put("/api/auth/me/photo", files=photo, headers=signed).status_code == 401
    finally:
        app.dependency_overrides.clear()


def _nobody():
    raise HTTPException(status_code=401, detail="Log in.")


# --- Values nothing can hold ------------------------------------------------


@pytest.mark.parametrize("rating", ["1e400", '"Infinity"'])
def test_an_endless_number_is_a_bad_request(client, rating):
    app.dependency_overrides[get_db] = lambda: None
    app.dependency_overrides[get_current_user] = lambda: User(id=uuid.uuid4(), email="a@b.co")
    try:
        answer = client.post(
            "/api/reviews",
            content=f'{{"order_id":"{uuid.uuid4()}","product_id":"p","rating":{rating},"comment":"Long enough"}}',
            headers={"Content-Type": "application/json"},
        )
    finally:
        app.dependency_overrides.clear()
    assert answer.status_code == 422


def test_a_cart_has_a_most_lines():
    from app.schemas.delivery import DeliveryQuoteRequest
    from app.schemas.voucher import PromotionCalculateRequest, VoucherSuggestionsRequest

    lines = [{"product_id": f"p{n}", "title": "x", "quantity": 1, "unit_price": 1} for n in range(101)]
    for schema in (VoucherSuggestionsRequest, PromotionCalculateRequest):
        assert len(schema(items=lines[:100]).items) == 100
        with pytest.raises(ValidationError):
            schema(items=lines)
    with pytest.raises(ValidationError):
        DeliveryQuoteRequest(subtotal=1, items=lines)


# --- The assistant ----------------------------------------------------------


def test_an_absurd_price_does_not_break_the_assistant():
    from app.services.assistant_catalog_search import parse_max_price_cedis

    assert parse_max_price_cedis("shoes under GHS 150.50") == 150
    assert isinstance(parse_max_price_cedis("under " + "1" * 1900), int)


def test_the_assistant_does_not_describe_a_hidden_product(db, client):
    store = Store(id=f"s-{uuid.uuid4().hex[:8]}", slug=uuid.uuid4().hex, title="Quiet shop", image_key="", status="active", is_active=True)
    db.add(store)
    db.flush()
    product = Product(
        id=f"p-{uuid.uuid4().hex[:8]}", title="Not launched yet", image_key="", price=10, stock=5, status="draft", is_active=False, store_id=store.id
    )
    db.add(product)
    db.flush()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_optional_current_user] = lambda: None
    try:
        hidden = client.get("/api/assistant/session", params={"product_id": product.id})
        assert "Not launched yet" not in hidden.text
        product.status, product.is_active = "active", True
        db.flush()
        assert "Not launched yet" in client.get("/api/assistant/session", params={"product_id": product.id}).text
        assert client.get("/api/assistant/session", params={"store_id": "a" * 65}).status_code == 422
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("route", ["https://evil.example", "//evil.example", "tel:*170#", "javascript:alert(1)", "/\\\\evil.example"])
def test_the_assistant_offers_no_button_out_of_the_app(route):
    from app.services.assistant_service import _serialize_assistant_actions

    inside = {"label": "Order", "route": "/(root)/screens/profileScreens/orders/[orderId]", "params": {"orderId": "1"}}
    assert [a.label for a in _serialize_assistant_actions([{"label": "Refund", "route": route}, inside])] == ["Order"]


def test_a_customer_name_is_not_a_sum_in_the_export(db, monkeypatch):
    from types import SimpleNamespace

    from app.controllers import customer_segmentation_controller as controller

    person = SimpleNamespace(email="a@b.co", name='=HYPERLINK("https://evil.example"),x', lifetime_spend=1, churn_risk_score=0)
    monkeypatch.setattr(controller, "require_admin", lambda user: None)
    monkeypatch.setattr(controller.CustomerSegmentationService, "get_segment_users", lambda *a, **k: [person])
    segment = next(iter(controller.CustomerSegment)).name
    row = controller.export_segment_for_campaign(db, None, segment)["csv"].splitlines()[1]
    assert row == f"""a@b.co,"'=HYPERLINK(""https://evil.example""),x",{segment},1,0"""


def test_no_form_falls_over_a_value_of_the_wrong_kind():
    """Clean-ups run before the type is checked, so each has to let odd values through to that check."""
    fallen = []
    for module in pkgutil.iter_modules(schemas.__path__):
        for form in vars(importlib.import_module(f"app.schemas.{module.name}")).values():
            if not (isinstance(form, type) and issubclass(form, BaseModel)):
                continue
            for field in form.model_fields:
                for value in (5, 1.5, 1e400, True, [1], [[None]], {"a": 1}, "", None):
                    try:
                        form.model_validate({field: value})
                    except ValidationError:
                        pass
                    except Exception as exc:
                        fallen.append(f"{form.__name__}.{field} {value!r}: {exc}")
    assert not fallen


# --- Photos -----------------------------------------------------------------


def _photo(kind: str) -> bytes:
    picture = Image.radial_gradient("L").convert("RGB").resize((200, 120))
    exif = Image.Exif()
    exif[ORIENTATION] = 6
    exif[0x010F] = "PhoneMaker"
    exif.get_ifd(GPS).update({1: "N", 2: (5.0, 36.0, 13.0), 3: "W", 4: (0.0, 11.0, 13.0)})
    out = io.BytesIO()
    more = {"comment": b"PhoneMaker"} if kind == "JPEG" else {}
    picture.save(out, kind, exif=exif, xmp=b"<x:xmpmeta>PhoneMaker</x:xmpmeta>", icc_profile=b"colours", **more)
    return out.getvalue()


@pytest.mark.parametrize("kind", ["JPEG", "PNG", "WEBP"])
def test_a_photo_no_longer_says_where_it_was_taken(kind):
    before = _photo(kind)
    assert Image.open(io.BytesIO(before)).getexif().get_ifd(GPS)
    after = without_hidden_details(f"image/{kind.lower()}", before + b"<script>")
    was, now = Image.open(io.BytesIO(before)), Image.open(io.BytesIO(after))
    assert not now.getexif().get_ifd(GPS)
    assert b"PhoneMaker" not in after and b"<script>" not in after
    assert now.tobytes() == was.tobytes()
    assert now.info.get("icc_profile") == b"colours"
    if kind == "JPEG":
        assert now.getexif().get(ORIENTATION) == 6


def test_a_photo_loses_every_extra_part_a_camera_adds():
    def part(marker: int, body: bytes) -> bytes:
        return bytes([0xFF, marker]) + (len(body) + 2).to_bytes(2, "big") + body

    before = _photo("JPEG")
    # Content credentials, a maker's own part, and a stray byte some cameras leave.
    odd = before[:2] + part(0xEB, b"JP made at 5.6N") + part(0xE5, b"PhoneMaker") + b"\x00" + before[2:]
    after = without_hidden_details("image/jpeg", odd)
    now = Image.open(io.BytesIO(after))
    assert b"5.6N" not in after and b"PhoneMaker" not in after and not now.getexif().get_ifd(GPS)
    assert now.tobytes() == Image.open(io.BytesIO(before)).tobytes()

    see_through = io.BytesIO()
    Image.new("P", (20, 20)).save(see_through, "PNG", transparency=0)
    plain = see_through.getvalue()
    body = b"caBX" + b"made at 5.6N"
    credentials = (len(body) - 4).to_bytes(4, "big") + body + zlib.crc32(body).to_bytes(4, "big")
    assert without_hidden_details("image/png", plain[:33] + credentials + plain[33:]) == plain


@pytest.mark.parametrize("data", [b"", b"\xff\xd8\xff", b"\xff\xd8" + b"\xff" * 50, b"\x89PNG\r\n\x1a\n1", b"RIFF\x00\x00\x00\x00WEBP"])
def test_a_broken_photo_is_left_for_the_other_checks(data):
    for kind in ("image/jpeg", "image/png", "image/webp"):
        without_hidden_details(kind, data)


def test_a_storage_refusal_keeps_its_details_to_itself():
    from app.services.media_service import _cloudinary_request_error

    class Refused:
        status_code = 401
        text = ""

        @staticmethod
        def json():
            return {"error": {"message": "Invalid Signature. String to sign - 'folder=odos/products'"}}

    assert "Signature" not in _cloudinary_request_error(Refused()).detail


# --- Guessing promo codes ---------------------------------------------------


def test_the_cart_is_no_place_to_guess_promo_codes(db, make_user, monkeypatch):
    from app.controllers.voucher_controller import count_unknown_code
    from app.core import rate_limit

    counted: list[str] = []
    monkeypatch.setattr(rate_limit, "enforce_rate_limits_with_memory_fallback", lambda rules: counted.extend(r.scope for r in rules))
    user = make_user()
    count_unknown_code(db, user, None)
    assert counted == []
    count_unknown_code(db, user, "nobody-made-this")
    assert counted == ["vouchers:wrong-code:user"]

    db.add(Voucher(code="REALCODE9", title="Real", reward_text="5 off", scope="odos", discount_type="fixed", discount_value=5))
    db.flush()
    count_unknown_code(db, user, "realcode9")
    assert len(counted) == 1


def test_after_too_many_wrong_codes_a_right_one_is_not_given_away(db, make_user):
    from app.controllers.voucher_controller import count_unknown_code

    db.add(Voucher(code="REALCODE8", title="Real", reward_text="5 off", scope="odos", discount_type="fixed", discount_value=5))
    db.flush()
    guesser, honest = make_user(), make_user()
    for n in range(60):
        count_unknown_code(db, guesser, f"guess-{n}")
    for code in ("one-more-guess", "realcode8"):
        with pytest.raises(HTTPException) as refused:
            count_unknown_code(db, guesser, code)
        assert refused.value.status_code == 429
    count_unknown_code(db, guesser, None)
    count_unknown_code(db, honest, "realcode8")


# --- What a shopper's phone does when they tap ------------------------------


def test_a_shop_cannot_leave_a_number_or_email_that_acts():
    from app.controllers.vendor_controller import _refuse_contact_that_acts

    _refuse_contact_that_acts("+233 24 000 0000", "shop@example.com")
    _refuse_contact_that_acts(None, "")
    for phone, email in (("*170*1#", None), ("%2A170%23123", None), (None, "a@b.co?bcc=x@y.z")):
        with pytest.raises(HTTPException) as refused:
            _refuse_contact_that_acts(phone, email)
        assert refused.value.status_code == 422
