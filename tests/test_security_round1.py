"""Regression tests for the QA operation's round-1 security fixes.

SEC-001  Admin routers that checked only `role == ADMIN` instead of the RBAC
         permission system (customer segmentation incl. a PII export, admin
         analytics, e-mail marketing, and the admin branch of the public
         booking / quotation loaders).
SEC-002  The loyalty-notification e-mail endpoint had no authorisation at all
         and answered differently for unknown and known user ids.
SEC-003  Open redirect on the unauthenticated Paystack bounce page.
SEC-004  Payment configuration (secret fingerprints, provider mode) on an
         unauthenticated health endpoint.
SSRF     Server-side fetch of a client-influenced avatar URL.

The HTTP tests go through the real routes and the real `require_permission`
dependency, with administrators whose access is decided by real role rows in
the test database -- the same shape as the live `qa.support` account that
reproduced SEC-001.
"""

from __future__ import annotations

import socket
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core import config as config_module
from app.core.auth import get_current_user, get_optional_current_user
from app.core.database import get_db
from app.models import User, UserRole

# --------------------------------------------------------------------------
# Fixtures: administrators with real roles, and a client that is "them"
# --------------------------------------------------------------------------

#: The live `qa.support` role ("Customer Support Manager"): no analytics,
#: no marketing, no services, no settings.
SUPPORT_CODES = {
    "dashboard.view", "support.view", "support.respond", "support.manage",
    "users.view", "users.update", "users.suspend",
    "orders.view", "orders.view_customer_details",
    "returns.view", "returns.decide",
}
ANALYST_CODES = {"dashboard.view", "analytics.view", "analytics.export"}
MARKETING_CODES = {"dashboard.view", "analytics.view", "notifications.view", "notifications.send"}


@pytest.fixture
def rbac_admin(db):
    """Make an administrator governed by one role holding exactly `codes`."""
    from app.models.admin_rbac import AdminRole, AdminRolePermission, AdminUserRole
    from app.services.admin_rbac_seed import sync_permission_catalogue

    sync_permission_catalogue(db)

    def _make(codes: set[str]) -> User:
        user = User(
            full_name="QA Admin",
            email=f"qa-admin-{uuid.uuid4().hex[:10]}@example.com",
            role=UserRole.ADMIN,
            admin_permission="rbac",
        )
        db.add(user)
        role = AdminRole(
            slug=f"qa-role-{uuid.uuid4().hex[:10]}", name=f"QA role {uuid.uuid4().hex[:6]}",
            description="", is_system=False, is_active=True,
        )
        db.add(role)
        db.flush()
        for code in codes:
            db.add(AdminRolePermission(role_id=role.id, permission_code=code))
        db.add(AdminUserRole(user_id=user.id, role_id=role.id))
        db.flush()
        return user

    return _make


@pytest.fixture
def super_admin(db):
    user = User(
        full_name="QA Super",
        email=f"qa-super-{uuid.uuid4().hex[:10]}@example.com",
        role=UserRole.ADMIN,
        admin_permission="super_admin",
    )
    db.add(user)
    db.flush()
    return user


@pytest.fixture
def shopper(db):
    user = User(
        full_name="QA Shopper",
        email=f"qa-shopper-{uuid.uuid4().hex[:10]}@example.com",
        role=UserRole.CUSTOMER,
    )
    db.add(user)
    db.flush()
    return user


@pytest.fixture
def client_as(db):
    """A TestClient whose requests are made by `user` (None = anonymous)."""
    from app.main import app

    def _client(user: User | None) -> TestClient:
        def _current_user():
            if user is None:
                raise HTTPException(status_code=401, detail="Not authenticated")
            return user

        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = _current_user
        app.dependency_overrides[get_optional_current_user] = lambda: user
        return TestClient(app, raise_server_exceptions=True)

    yield _client
    for dep in (get_db, get_current_user, get_optional_current_user):
        app.dependency_overrides.pop(dep, None)


# --------------------------------------------------------------------------
# SEC-001: segmentation, analytics, e-mail marketing
# --------------------------------------------------------------------------

SEGMENTATION_READS = [
    "/api/customer-segmentation/overview",
    "/api/customer-segmentation/segment/new/stats",
    "/api/customer-segmentation/segment/new",
    "/api/customer-segmentation/churn-risk",
    f"/api/customer-segmentation/user/{uuid.uuid4()}",
]
ANALYTICS_READS = [
    "/api/admin/analytics/customers",
    "/api/admin/analytics/revenue",
    "/api/admin/analytics/products",
    "/api/admin/analytics/inventory",
    "/api/admin/analytics/categories",
    "/api/admin/analytics/vendors",
]
EXPORT = "/api/customer-segmentation/segment/new/export"


@pytest.mark.parametrize(
    "path",
    ["/api/customer-segmentation/overview", "/api/customer-segmentation/segment/new/stats",
     EXPORT, *ANALYTICS_READS],
)
def test_support_admin_is_refused_analytics_and_segmentation(rbac_admin, client_as, path):
    """The live reproduction: Customer Support Manager got 200 on all of these."""
    response = client_as(rbac_admin(SUPPORT_CODES)).get(path)
    assert response.status_code == 403, (path, response.text)


@pytest.mark.parametrize("path", [*SEGMENTATION_READS, EXPORT, *ANALYTICS_READS])
def test_shoppers_are_refused(shopper, client_as, path):
    assert client_as(shopper).get(path).status_code == 403


@pytest.mark.parametrize("path", [*SEGMENTATION_READS, *ANALYTICS_READS])
def test_analytics_role_reads_analytics(rbac_admin, client_as, path):
    response = client_as(rbac_admin(ANALYST_CODES)).get(path)
    assert response.status_code == 200, (path, response.text)


def test_analytics_role_cannot_export_customer_emails(rbac_admin, client_as):
    """`analytics.export` is not `users.export`: a bulk e-mail CSV is
    customer data, a deliberately unassigned sensitive permission."""
    assert client_as(rbac_admin(ANALYST_CODES)).get(EXPORT).status_code == 403


@pytest.mark.parametrize("path", [*SEGMENTATION_READS, EXPORT, *ANALYTICS_READS])
def test_super_admin_keeps_everything(super_admin, client_as, path):
    assert client_as(super_admin).get(path).status_code == 200, path


def test_users_export_grants_the_export(rbac_admin, client_as):
    assert client_as(rbac_admin({"users.export"})).get(EXPORT).status_code == 200


def test_member_rows_are_pseudonymous_without_contact_permission(
    db, rbac_admin, client_as, monkeypatch
):
    from app.services.customer_segmentation_service import (
        CustomerSegment,
        CustomerSegmentationService,
    )

    profile = SimpleNamespace(
        user_id="u-1", email="someone@example.com", name="Some One",
        lifetime_spend=10.0, total_orders=1, engagement_score=0.5,
        churn_risk_score=0.9, days_since_last_purchase=40,
        segment=CustomerSegment.NEW,
    )
    monkeypatch.setattr(
        CustomerSegmentationService, "get_segment_users",
        staticmethod(lambda *_a, **_k: [profile]),
    )
    monkeypatch.setattr(
        CustomerSegmentationService, "get_churn_risk_users",
        staticmethod(lambda *_a, **_k: [profile]),
    )

    analyst = client_as(rbac_admin(ANALYST_CODES))
    members = analyst.get("/api/customer-segmentation/segment/new").json()["members"]
    churn = analyst.get("/api/customer-segmentation/churn-risk").json()["users"]
    assert members[0]["email"] is None and members[0]["name"] is None
    assert churn[0]["email"] is None and churn[0]["name"] is None
    assert members[0]["lifetime_spend"] == 10.0

    trusted = client_as(rbac_admin(ANALYST_CODES | {"users.view_sensitive_information"}))
    members = trusted.get("/api/customer-segmentation/segment/new").json()["members"]
    assert members[0]["email"] == "someone@example.com"


MARKETING_WRITES = [
    ("/api/email-marketing/send", {"recipient_emails": ["x@example.com"], "subject": "s",
                                   "template": "promo_offer", "variables": {}}),
    ("/api/email-marketing/campaigns/abandoned-cart", None),
    ("/api/email-marketing/campaigns/reengagement", None),
    ("/api/email-marketing/campaigns/welcome", None),
    ("/api/email-marketing/notifications/loyalty",
     {"user_id": str(uuid.uuid4()), "points_earned": 5, "tier": "Gold"}),
]


@pytest.mark.parametrize("path,body", MARKETING_WRITES)
def test_support_admin_cannot_send_marketing_email(rbac_admin, client_as, path, body):
    response = client_as(rbac_admin(SUPPORT_CODES)).post(path, json=body)
    assert response.status_code == 403, (path, response.text)


def test_marketing_templates_need_a_notifications_permission(rbac_admin, client_as):
    assert client_as(rbac_admin(SUPPORT_CODES)).get("/api/email-marketing/templates").status_code == 403
    assert client_as(rbac_admin(MARKETING_CODES)).get("/api/email-marketing/templates").status_code == 200


# --------------------------------------------------------------------------
# SEC-002: loyalty notification
# --------------------------------------------------------------------------

def _loyalty(client: TestClient, user_id: str):
    return client.post(
        "/api/email-marketing/notifications/loyalty",
        json={"user_id": user_id, "points_earned": 10, "tier": "Gold"},
    )


def test_a_shopper_cannot_send_loyalty_email(shopper, client_as):
    """The original finding: a plain shopper got 200 here."""
    assert _loyalty(client_as(shopper), str(shopper.id)).status_code == 403


def test_loyalty_answer_does_not_reveal_whether_the_user_exists(
    rbac_admin, shopper, client_as, monkeypatch
):
    from app.services.email_marketing_service import SendGridEmailService

    sent: list[str] = []
    monkeypatch.setattr(
        SendGridEmailService, "send_email",
        lambda self, recipient, *_a, **_k: sent.append(recipient.email) or False,
    )
    client = client_as(rbac_admin(MARKETING_CODES))
    existing = _loyalty(client, str(shopper.id))
    missing = _loyalty(client, str(uuid.uuid4()))
    malformed = _loyalty(client, "not-a-uuid")

    assert existing.status_code == missing.status_code == malformed.status_code == 200
    assert existing.json() == missing.json() == malformed.json()
    assert sent == [shopper.email]


@pytest.mark.parametrize("points", [0, -5, 10_000_000])
def test_loyalty_points_are_bounded(rbac_admin, shopper, client_as, points):
    response = client_as(rbac_admin(MARKETING_CODES)).post(
        "/api/email-marketing/notifications/loyalty",
        json={"user_id": str(shopper.id), "points_earned": points, "tier": "Gold"},
    )
    assert response.status_code == 422


# --------------------------------------------------------------------------
# SEC-001: bookings and quotations
# --------------------------------------------------------------------------

class _Db:
    """Just enough session for the loaders: one booking/quotation, one store."""

    def __init__(self, obj, store):
        self.obj, self.store = obj, store

    def scalar(self, *_a, **_k):
        return self.obj

    def get(self, model, _pk, **_k):
        from app.models import Store

        return self.store if model is Store else self.obj


CUSTOMER_ID, PROVIDER_ID = uuid.uuid4(), uuid.uuid4()


def _booking(status="pending_payment"):
    return SimpleNamespace(
        id=uuid.uuid4(), customer_user_id=CUSTOMER_ID, provider_user_id=PROVIDER_ID,
        store_id="store-1", status=status,
    )


def _quotation():
    return SimpleNamespace(id=uuid.uuid4(), customer_user_id=CUSTOMER_ID, store_id="store-1")


def _store():
    return SimpleNamespace(id="store-1", vendor_user_id=PROVIDER_ID)


def _staff(**kw):
    return SimpleNamespace(id=uuid.uuid4(), role=UserRole.ADMIN, admin_permission="rbac", **kw)


@pytest.fixture
def grant(monkeypatch):
    """Decide what `has_permission` answers for the loaders."""

    def _grant(*codes: str):
        monkeypatch.setattr(
            "app.services.admin_rbac.has_permission",
            lambda _db, _user, code: code in codes,
        )

    return _grant


def test_admin_without_services_permission_cannot_read_a_booking(grant):
    from app.controllers.service_controller import _load_booking_for

    grant("support.view", "users.view")
    with pytest.raises(HTTPException) as caught:
        _load_booking_for(_Db(_booking(), _store()), uuid.uuid4(), _staff())
    assert caught.value.status_code == 404


def test_admin_with_services_view_reads_a_booking(grant):
    from app.controllers.service_controller import _load_booking_for

    grant("services.view")
    _, role = _load_booking_for(_Db(_booking(), _store()), uuid.uuid4(), _staff())
    assert role == "admin"


def test_admin_without_services_permission_cannot_read_a_quotation(grant):
    from app.controllers.service_controller import _load_quotation_for

    grant("support.view")
    with pytest.raises(HTTPException) as caught:
        _load_quotation_for(_Db(_quotation(), _store()), uuid.uuid4(), _staff())
    assert caught.value.status_code == 404


def test_admin_who_is_the_customer_acts_as_the_customer(grant):
    """Party checks come first: staff booking a service are customers."""
    from app.controllers.service_controller import _load_booking_for

    grant("services.view")
    me = _staff()
    booking = _booking()
    booking.customer_user_id = me.id
    _, role = _load_booking_for(_Db(booking, _store()), uuid.uuid4(), me)
    assert role == "customer"


def test_admin_cannot_force_a_booking_transition_on_the_party_endpoint(grant):
    """Reproduced live: pending_payment -> confirmed, i.e. skipping payment."""
    from app.controllers.service_controller import transition_booking

    grant("services.view", "services.moderate", "services.resolve_disputes")
    booking = _booking("pending_payment")
    with pytest.raises(HTTPException) as caught:
        transition_booking(
            _Db(booking, _store()), booking.id,
            SimpleNamespace(to_status="confirmed", note=None), _staff(),
        )
    assert caught.value.status_code == 403
    assert booking.status == "pending_payment"


def test_admin_cannot_quote_on_the_providers_behalf(grant):
    from app.controllers.service_controller import send_provider_quotation

    grant("services.view")
    with pytest.raises(HTTPException) as caught:
        send_provider_quotation(
            _Db(_quotation(), _store()), uuid.uuid4(),
            SimpleNamespace(amount=100, message=None, estimated_duration_minutes=None),
            _staff(),
        )
    assert caught.value.status_code == 403


@pytest.mark.parametrize(
    "current,target",
    [("pending_payment", "confirmed"), ("pending_payment", "expired"), ("pending_provider", "expired")],
)
def test_the_state_machine_keeps_payment_and_expiry_for_the_system(current, target):
    from app.services.service_booking_state import can_transition

    assert not can_transition(current, target, actor_role="admin").allowed
    assert can_transition(current, target, actor_role="system").allowed


# --------------------------------------------------------------------------
# SEC-003: payment return redirect
# --------------------------------------------------------------------------

REDIRECT = "/api/payments/paystack/redirect"


def _bounce(client: TestClient, return_url: str, **extra) -> str:
    response = client.get(REDIRECT, params={"return_url": return_url, **extra})
    assert response.status_code == 200
    body = response.text
    start = body.index('content="0;url=') + len('content="0;url=')
    import html

    return html.unescape(body[start: body.index('"', start)])


def _web_origin() -> str:
    return config_module.settings.storefront_url.rstrip("/")


@pytest.mark.parametrize(
    "hostile",
    [
        "https://evil.example/pwn",
        "//evil.example/pwn",
        "javascript:alert(1)",
        "data:text/html,hi",
        "https://evil.example\\@localhost:3000/",
        "http://localhost:3000@evil.example/",
        "https://odos.market.evil.example/",
        "ftp://localhost:3000/",
    ],
)
def test_off_site_return_urls_fall_back_to_the_storefront(client_as, hostile):
    target = _bounce(client_as(None), hostile)
    assert target.startswith(_web_origin() + "/payment/return"), target
    assert "evil" not in target


def test_own_web_return_url_is_kept_with_only_gateway_params(client_as):
    own = _web_origin() + "/payment/return?kind=order"
    target = _bounce(client_as(None), own, reference="R1", trxref="T1", leaked_ref="abc123")
    assert target.startswith(_web_origin() + "/payment/return?")
    assert "kind=order" in target and "reference=R1" in target and "trxref=T1" in target
    assert "leaked_ref" not in target


def test_the_app_deep_link_is_kept(client_as):
    target = _bounce(client_as(None), "odosmobileexpo://payments/return", reference="R2")
    assert target.startswith("odosmobileexpo://payments/return")
    assert "reference=R2" in target


def test_expo_go_links_only_outside_production(client_as, monkeypatch):
    settings_type = type(config_module.settings)
    monkeypatch.setattr(settings_type, "environment_is_production", property(lambda _s: False))
    assert _bounce(client_as(None), "exp://192.168.1.5:8081/--/payments/return").startswith("exp://")
    monkeypatch.setattr(settings_type, "environment_is_production", property(lambda _s: True))
    assert _bounce(client_as(None), "exp://192.168.1.5:8081/--/payments/return").startswith(_web_origin())


def test_the_script_redirect_cannot_close_its_script_element(client_as):
    response = client_as(None).get(
        REDIRECT, params={"return_url": _web_origin() + "/payment/return?x=</script><script>alert(1)//"}
    )
    script = response.text.split("<script>", 1)[1]
    assert "</script><script>alert" not in script


def test_checkout_callback_urls_are_sanitised_at_the_source():
    from app.core.return_urls import client_return_url

    assert client_return_url(None, "odosmobileexpo://payments/return") == "odosmobileexpo://payments/return"
    assert client_return_url("https://evil.example/x", "odosmobileexpo://x").startswith(_web_origin())
    own = _web_origin() + "/payment/return"
    assert client_return_url(own, "odosmobileexpo://x") == own


# --------------------------------------------------------------------------
# SEC-004: payments health
# --------------------------------------------------------------------------

CONFIG_KEYS = {"api_key_set", "api_key_fingerprint", "webhook_secret_set",
               "webhook_secret_fingerprint", "base_url"}


def test_anonymous_payments_health_is_readiness_only(client_as):
    body = client_as(None).get("/api/health/payments").json()
    assert set(body["kutanapay"]) == {"ready_to_collect", "ready_to_confirm"}
    assert "paystack" not in body
    assert "wallet_topups_allowed" in body


def test_admin_without_settings_view_gets_readiness_only(rbac_admin, client_as):
    body = client_as(rbac_admin(SUPPORT_CODES)).get("/api/health/payments").json()
    assert not CONFIG_KEYS & set(body["kutanapay"])


def test_super_admin_gets_the_payment_configuration(super_admin, client_as):
    body = client_as(super_admin).get("/api/health/payments").json()
    assert CONFIG_KEYS <= set(body["kutanapay"])
    assert {"mode", "payouts_enabled"} <= set(body["paystack"])


# --------------------------------------------------------------------------
# SSRF hardening: avatar import
# --------------------------------------------------------------------------

GOOGLE = "https://lh3.googleusercontent.com/a/ACg8ocK=s96-c"


@pytest.mark.parametrize(
    "url",
    [
        "http://lh3.googleusercontent.com/a/x",                 # not https
        "https://169.254.169.254/latest/meta-data/",             # metadata IP
        "http://169.254.169.254/?googleusercontent.com",         # the old substring bypass
        "https://evil.example/googleusercontent.com/a.png",
        "https://googleusercontent.com.evil.example/a.png",
        "https://user@lh3.googleusercontent.com/a",              # userinfo
        "https://lh3.googleusercontent.com:8443/a",              # odd port
        "https://localhost/a.png",
        "file:///etc/passwd",
        "https://lh3.googleusercontent.com\\@evil.example/",
    ],
)
def test_avatar_urls_outside_google_are_refused(url):
    from app.services.media_service import normalize_remote_avatar_url

    assert normalize_remote_avatar_url(url) is None


def test_google_avatar_url_is_normalised():
    from app.services.media_service import normalize_remote_avatar_url

    assert normalize_remote_avatar_url(GOOGLE) == "https://lh3.googleusercontent.com/a/ACg8ocK=s256-c"


def _storage_on(monkeypatch):
    settings_type = type(config_module.settings)
    monkeypatch.setattr(settings_type, "s3_is_configured", property(lambda _s: True))


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "192.168.1.1", "::1"])
def test_avatar_fetch_refuses_private_resolution(monkeypatch, address):
    from app.services import media_service

    _storage_on(monkeypatch)
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *_a, **_k: [(family, socket.SOCK_STREAM, 6, "", (address, 443))],
    )

    def _no_fetch(*_a, **_k):
        raise AssertionError("must not fetch a URL that resolves to a private address")

    monkeypatch.setattr(media_service.requests, "get", _no_fetch)
    assert media_service.import_avatar_from_url(GOOGLE) is None


def test_avatar_fetch_does_not_follow_redirects(monkeypatch):
    from app.services import media_service

    _storage_on(monkeypatch)
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda *_a, **_k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("142.250.0.1", 443))],
    )
    seen: dict = {}

    class _Redirect:
        is_redirect = True
        status_code = 302
        headers = {"location": "http://169.254.169.254/"}

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

    def _get(url, **kwargs):
        seen.update(kwargs)
        return _Redirect()

    monkeypatch.setattr(media_service.requests, "get", _get)
    result = media_service.import_avatar_from_url(GOOGLE)
    assert seen.get("allow_redirects") is False
    # Not imported: the Google URL itself is kept for the browser to load.
    assert result == "https://lh3.googleusercontent.com/a/ACg8ocK=s256-c"
