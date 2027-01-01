"""A request nobody answers is closed, and a shop's new campaign is put in front of ODOS."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import select, update

from app.controllers import vendor_campaigns_controller as campaigns
from app.models import NotificationEvent, Store
from app.models.service import Service, ServiceQuotation
from app.services.service_notifications import notify_quotation_unanswered
from app.services.service_quotation_service import (
    UNANSWERED_REQUEST_DAYS,
    close_unanswered_requests,
)


def _shop(db, make_user) -> Store:
    key = uuid.uuid4().hex[:8]
    store = Store(
        id=f"store_{key}", slug=f"s-{key}", title="Osu Tailors", image_key="bag",
        vendor_user_id=make_user("vendor").id,
    )
    db.add(store)
    db.flush()
    return store


def _request(db, store: Store, customer, *, days_old: float, status: str = "requested") -> ServiceQuotation:
    key = uuid.uuid4().hex[:8]
    service = Service(
        id=f"svc_{key}", slug=f"svc-{key}", title="Made to measure", store_id=store.id,
        vendor_user_id=store.vendor_user_id, pricing_model="quote", booking_type="quote",
        payment_timing="upfront", base_price=0, currency="GHS", status="active",
        buffer_minutes=0, lead_time_hours=2, max_advance_days=60,
    )
    db.add(service)
    db.flush()
    quotation = ServiceQuotation(
        reference=f"QT-{key}", service_id=service.id, store_id=store.id,
        customer_user_id=customer.id, status=status, customer_brief="A dress for a wedding",
    )
    db.add(quotation)
    db.flush()
    db.execute(
        update(ServiceQuotation)
        .where(ServiceQuotation.id == quotation.id)
        .values(updated_at=datetime.now(UTC) - timedelta(days=days_old))
    )
    db.refresh(quotation)
    return quotation


def test_only_old_unanswered_requests_are_closed(db, make_user):
    store, customer = _shop(db, make_user), make_user()
    old = _request(db, store, customer, days_old=UNANSWERED_REQUEST_DAYS + 1)
    recent = _request(db, store, customer, days_old=UNANSWERED_REQUEST_DAYS - 1)
    priced = _request(db, store, customer, days_old=UNANSWERED_REQUEST_DAYS + 1, status="sent")

    closed = {quotation.id for quotation in close_unanswered_requests(db)}

    assert old.id in closed and old.status == "expired"
    assert not closed & {recent.id, priced.id}
    assert (recent.status, priced.status) == ("requested", "sent")


def test_the_customer_is_told(db, make_user):
    store, customer = _shop(db, make_user), make_user()
    quotation = _request(db, store, customer, days_old=UNANSWERED_REQUEST_DAYS + 1)

    notify_quotation_unanswered(db, quotation)
    db.flush()

    told = db.scalars(
        select(NotificationEvent).where(NotificationEvent.user_id == customer.id)
    ).all()
    assert [event.title for event in told] == ["No answer to your request"]


def test_odos_hears_about_a_shops_new_campaign(db, make_user, monkeypatch):
    store = _shop(db, make_user)
    texts: list[tuple[str, str]] = []
    monkeypatch.setattr(campaigns, "get_vendor_store", lambda *_: store)
    monkeypatch.setattr(
        campaigns, "notify_admins_by_sms", lambda _db, *, feature, message: texts.append((feature, message))
    )
    payload = SimpleNamespace(
        title="Wedding season", subtitle=None, description=None, banner_image_url=None,
        starts_at=None, ends_at=None, product_ids=None, eligibility_rules=None,
    )

    made = campaigns.create_vendor_campaign(db, make_user("vendor"), payload)

    assert made["status"] == "draft"
    [(feature, message)] = texts
    assert feature == "promotions"
    assert "Osu Tailors" in message and "Wedding season" in message
