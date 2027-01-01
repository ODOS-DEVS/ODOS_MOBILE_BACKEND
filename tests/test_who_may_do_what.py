"""Holes an attacker with an ordinary account walked through, each closed for good."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.controllers import admin_rbac_controller as rbac
from app.controllers import vendor_controller
from app.core.database import get_db
from app.core.security import create_access_token
from app.models import MerchandisingCampaign, MerchandisingCampaignStore, Store, User, UserRole
from app.models.admin_rbac import AdminPermissionOverride, AdminRole, AdminRolePermission
from app.models.user import VendorStatus
from app.services.admin_rbac_seed import sync_permission_catalogue
from app.services.image_host_policy import own_picture
from app.services.realtime_service import realtime_manager


@pytest.fixture
def client(db):
    from app.main import app

    app.dependency_overrides[get_db] = lambda: db
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.pop(get_db, None)


def _as(user: User) -> dict:
    token = create_access_token(str(user.id), token_version=user.token_version or 0)
    return {"Authorization": f"Bearer {token}"}


def _seller(db) -> tuple[User, Store]:
    seller = User(
        full_name="QA Seller",
        email=f"qa-{uuid.uuid4().hex[:10]}@example.com",
        role=UserRole.VENDOR,
        vendor_status=VendorStatus.APPROVED,
    )
    db.add(seller)
    db.flush()
    slug = f"qa-{uuid.uuid4().hex[:12]}"
    store = Store(id=slug, slug=slug, title="QA", image_key="qa", vendor_user_id=seller.id)
    db.add(store)
    db.flush()
    return seller, store


# --- campaigns -------------------------------------------------------------


def _campaign(db, *stores: Store, **extra) -> MerchandisingCampaign:
    campaign = MerchandisingCampaign(
        slug=uuid.uuid4().hex, title="Harmattan sale", status="draft", **extra
    )
    db.add(campaign)
    db.flush()
    for store in stores:
        db.add(MerchandisingCampaignStore(campaign_id=campaign.id, store_id=store.id))
    db.flush()
    return campaign


def test_a_shop_featured_by_odos_cannot_read_or_rewrite_the_campaign(db, client, make_user):
    admin = make_user("admin")
    admin.admin_permission = "super_admin"
    seller, store = _seller(db)
    _, other = _seller(db)
    alone = client.post(
        "/api/admin/merchandising-campaigns",
        headers=_as(admin),
        json={"title": "Harmattan sale", "slug": uuid.uuid4().hex, "status": "draft", "store_ids": [store.id]},
    )
    assert alone.status_code in (200, 201), alone.text
    copy = client.post(f"/api/admin/merchandising-campaigns/{alone.json()['id']}/duplicate", headers=_as(admin)).json()
    for campaign in (
        _campaign(db, store, other),
        _campaign(db, store, allow_vendor_opt_in=True),
        db.get(MerchandisingCampaign, uuid.UUID(alone.json()["id"])),
        db.get(MerchandisingCampaign, uuid.UUID(copy["id"])),
    ):
        path = f"/api/vendor/campaigns/{campaign.id}"
        assert client.get(path, headers=_as(seller)).status_code == 404
        assert client.put(path, headers=_as(seller), json={"title": "Mine now"}).status_code == 404
        assert campaign.title.startswith("Harmattan sale")
    assert client.get("/api/vendor/campaigns", headers=_as(seller)).json() == []


def test_a_shop_still_runs_its_own_campaign(db, client):
    seller, _ = _seller(db)
    made = client.post("/api/vendor/campaigns", headers=_as(seller), json={"title": "Clearance"})
    path = f"/api/vendor/campaigns/{made.json()['id']}"
    assert client.put(path, headers=_as(seller), json={"title": "Last chance"}).status_code == 200
    assert client.get(path, headers=_as(seller)).json()["title"] == "Last chance"
    assert client.get("/api/vendor/campaigns/not-an-id", headers=_as(seller)).status_code == 404


# --- payments --------------------------------------------------------------


def test_payment_status_is_only_told_to_the_buyer(db, client, make_user, make_order, monkeypatch):
    from app.controllers import payment_methods_controller as payments

    asked = []

    async def verify(request):
        asked.append(request.order_id)
        return SimpleNamespace(
            status="success", order_id=request.order_id, provider=SimpleNamespace(value="momo_mtn"),
            transaction_id="t", amount_subunit=1, processor_fee_subunit=0, gateway_response=None,
        )

    monkeypatch.setattr(
        payments.PaymentProviderFactory, "get_provider", lambda _: SimpleNamespace(verify_payment=verify)
    )
    order = make_order()
    params = {"order_id": str(order.id), "provider": "momo_mtn"}
    path = "/api/payment-methods/verify"

    assert client.post(path, params=params, headers=_as(make_user())).json()["success"] is False
    assert asked == []
    assert client.post(path, params=params, headers=_as(db.get(User, order.user_id))).json()["success"] is True
    sneaky = {**params, "provider_reference": "../accounts"}
    assert client.post(path, params=sneaky, headers=_as(db.get(User, order.user_id))).status_code == 422


# --- administrators --------------------------------------------------------


@pytest.fixture
def desk(db, make_user):
    """A manager who may change permissions but holds nothing about payouts."""
    sync_permission_catalogue(db)
    actor, target = make_user(role="admin"), make_user(role="admin")
    for admin in (actor, target):
        admin.admin_permission = rbac.RBAC_MANAGED_FLAG
    db.add(AdminPermissionOverride(user_id=actor.id, permission_code="admins.manage_permissions", effect="grant"))
    db.flush()
    return actor, target


def test_lifting_a_denial_needs_the_permission_it_gives_back(db, desk):
    actor, target = desk
    db.add(AdminPermissionOverride(user_id=target.id, permission_code="payouts.approve", effect="deny"))
    db.flush()
    with pytest.raises(HTTPException) as caught:
        rbac.clear_override(db, actor, target.id, "payouts.approve")
    assert caught.value.status_code == 403


def test_switching_a_role_back_on_needs_the_permissions_it_holds(db, desk):
    actor, _ = desk
    role = AdminRole(slug=uuid.uuid4().hex[:20], name="Old finance", description="", is_active=False)
    db.add(role)
    db.flush()
    db.add(AdminRolePermission(role_id=role.id, permission_code="payouts.approve"))
    db.flush()
    change = SimpleNamespace(name=None, description=None, is_active=True, permission_codes=None)
    with pytest.raises(HTTPException) as caught:
        rbac.update_role(db, actor, role.id, change)
    assert caught.value.status_code == 403


def test_a_deactivated_administrator_is_signed_out_everywhere(db, desk, monkeypatch):
    actor, target = desk
    closed = []
    monkeypatch.setattr(realtime_manager, "close_user_sync", closed.append)
    target.expo_push_token = "ExponentPushToken[qa]"
    before = target.token_version or 0
    rbac.set_administrator_active(db, actor, target.id, active=False, reason="left")
    assert target.is_active is False
    assert target.token_version == before + 1
    assert target.expo_push_token is None
    assert closed == [str(target.id)]


def test_a_restart_does_not_hand_access_back(db, desk):
    """With the last role on the platform removed, the next start gave it back."""
    from sqlalchemy import delete, func, select

    from app.models.admin_rbac import AdminUserRole
    from app.services.admin_rbac_bootstrap import bootstrap_admin_rbac

    _, stripped = desk
    db.execute(delete(AdminUserRole))
    bootstrap_admin_rbac(db, wait=True)
    given = db.scalar(select(func.count()).where(AdminUserRole.user_id == stripped.id))
    assert given == 0


# --- uploads and links -----------------------------------------------------


def test_photos_for_someone_elses_order_are_never_stored(client, make_user, make_order, monkeypatch):
    from app.routes import orders

    stored = []

    async def keep(uploads, *, folder):
        stored.append(folder)
        return []

    monkeypatch.setattr(orders, "save_image_uploads", keep)
    answer = client.post(
        f"/api/orders/{make_order().id}/returns",
        headers=_as(make_user()),
        files={"images": ("a.jpg", b"\xff\xd8\xff", "image/jpeg")},
        data={"order_item_id": str(uuid.uuid4()), "request_type": "refund", "reason": "Broken"},
    )
    assert answer.status_code == 404
    assert stored == []


def test_return_evidence_must_be_our_own_pictures(client, make_user, make_order):
    user = make_user()
    answer = client.post(
        f"/api/orders/{make_order(user).id}/returns",
        headers=_as(user),
        json={
            "order_item_id": str(uuid.uuid4()), "request_type": "refund", "reason": "Broken",
            "evidence_image_urls": ["https://evil.example/track.gif"],
        },
    )
    assert answer.status_code == 422


def test_a_chat_does_not_load_a_strangers_picture(db, client, make_user):
    _, store = _seller(db)
    answer = client.post(
        f"/api/chat/threads/store/{store.id}",
        headers=_as(make_user()),
        json={"product_title": "Kente", "product_image_url": "https://evil.example/track.gif"},
    )
    assert answer.status_code < 300
    # A title that is no real listing is left out, and its picture with it.
    assert answer.json()["product"] is None


def test_a_team_photo_is_only_ever_one_of_ours():
    assert own_picture("https://evil.example/track.gif") is None
    ours = "https://res.cloudinary.com/odos/image/upload/v1/a.jpg"
    assert own_picture(ours) == ours


def test_gifting_vouchers_cannot_be_used_to_look_up_accounts(monkeypatch):
    from app.core import rate_limit
    from app.core.config import settings

    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(rate_limit, "enforce_rate_limits", lambda rules: False)
    seller = SimpleNamespace(id=uuid.uuid4())
    for _ in range(30):
        rate_limit.limit_voucher_gift(seller)
    with pytest.raises(HTTPException) as caught:
        rate_limit.limit_voucher_gift(seller)
    assert caught.value.status_code == 429


@pytest.mark.parametrize(
    "link", ["javascript:alert(1)", "javascript:1/alert(1)", "java\nscript:alert(1)", "\x01data:text/html,x"]
)
def test_a_shop_link_cannot_run_code(link):
    with pytest.raises(HTTPException):
        vendor_controller._refuse_links_that_run(None, link)


def test_ordinary_shop_links_are_fine():
    vendor_controller._refuse_links_that_run(
        "@shop", "instagram.com/shop", "https://shop.com:8080/a", "shop.com:8080", "0244123456", "", None
    )


def test_popular_is_not_a_tag_a_seller_can_take(db):
    strip = vendor_controller._strip_reserved_placement_tags
    assert strip(db, ["popular", "new-arrivals"]) == ["new-arrivals"]
    assert strip(db, ["popular"], ["popular"]) == ["popular"]


# --- every answer ----------------------------------------------------------


@pytest.mark.parametrize("path", ["/api/auth/me", "/privacy", "/no-such-page"])
def test_every_answer_carries_the_security_headers(client, path):
    headers = client.get(path).headers
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert "strict-transport-security" in headers


def test_a_body_that_is_not_json_is_the_callers_mistake(client, make_user, make_order):
    user = make_user()
    broken = {"content": "{oops", "headers": {**_as(user), "Content-Type": "application/json"}}
    assert client.post(f"/api/orders/{make_order(user).id}/returns", **broken).status_code == 422
    assert client.post("/api/admin/auth/login", **broken).status_code == 422
