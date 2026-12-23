"""Integration findings from the end-to-end harness (INT-001/002/004/005/007/008)."""

from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace

import pytest

from app.models import NotificationEvent, User, UserRole


# --- INT-001: shoppers see their own order status updates --------------------------

def test_order_status_updates_are_raised_with_a_shopper_kind():
    from app.services.notification_audience import ORDER_STATUS_UPDATE_KIND, SHOPPER, audience_for

    assert audience_for(ORDER_STATUS_UPDATE_KIND) == SHOPPER
    import app.controllers.admin.commerce as commerce
    import app.controllers.vendor_controller as vendor_controller

    for module in (vendor_controller, commerce):
        assert 'kind="vendor_order_update"' not in inspect.getsource(module)


def test_a_shopper_sees_their_status_update_and_the_counts_agree(db, make_user):
    from app.controllers.notification_controller import (
        create_notification_event,
        list_notification_events_page,
    )
    from app.services.notification_audience import ORDER_STATUS_UPDATE_KIND

    shopper = make_user()
    for kind in ("order_placed", ORDER_STATUS_UPDATE_KIND, "vendor_low_stock"):
        create_notification_event(db, shopper, kind=kind, title=kind, body=kind, icon="x")
    db.flush()

    page = list_notification_events_page(db, shopper, limit=50, offset=0)
    kinds = {item.kind for item in page.items}
    assert ORDER_STATUS_UPDATE_KIND in kinds
    assert "vendor_low_stock" not in kinds
    # total_count and unread_count count what the list shows, not hidden rows.
    assert page.total_count == len(page.items) == 2
    assert page.unread_count == 2


# --- INT-005: provider decision notice is committed --------------------------------

def test_the_provider_decision_route_commits_after_notifying():
    from app.routes.admin_services import post_provider_decision

    source = inspect.getsource(post_provider_decision)
    assert source.index("notify_provider_application_decided") < source.index("db.commit()")


# --- INT-004: quotation steps notify the party who must act ------------------------

class _QuoteDb:
    def __init__(self, provider, customer, store, service):
        self.objects = {"provider": provider, "customer": customer, "store": store, "service": service}

    def get(self, model, pk):
        from app.models.catalog import Store
        from app.models.service import Service

        if model is Store:
            return self.objects["store"]
        if model is Service:
            return self.objects["service"]
        if pk == self.objects["provider"].id:
            return self.objects["provider"]
        if pk == self.objects["customer"].id:
            return self.objects["customer"]
        return None


@pytest.fixture
def quote_world(monkeypatch):
    import app.services.service_notifications as notes

    sent: list[dict] = []
    monkeypatch.setattr(notes, "_notify_about", lambda _db, user, **kw: sent.append({"to": user, **kw}))
    provider = SimpleNamespace(id=uuid.uuid4())
    customer = SimpleNamespace(id=uuid.uuid4())
    store = SimpleNamespace(vendor_user_id=provider.id)
    service = SimpleNamespace(title="Deep cleaning")
    quotation = SimpleNamespace(id=uuid.uuid4(), reference="QT-1", store_id="store-1",
                                service_id="svc-1", customer_user_id=customer.id)
    return SimpleNamespace(db=_QuoteDb(provider, customer, store, service), sent=sent,
                           provider=provider, customer=customer, quotation=quotation)


def test_a_quote_request_tells_the_provider(quote_world):
    from app.services.service_notifications import notify_quotation_requested

    notify_quotation_requested(quote_world.db, quote_world.quotation)
    (note,) = quote_world.sent
    assert note["to"] is quote_world.provider
    assert note["kind"] == "quotation_requested"
    assert "Deep cleaning" in note["body"]


def test_a_quote_tells_the_customer_and_a_counter_tells_the_provider(quote_world):
    from app.services.service_notifications import notify_quotation_offer

    notify_quotation_offer(quote_world.db, quote_world.quotation, from_role="provider", amount=450)
    notify_quotation_offer(quote_world.db, quote_world.quotation, from_role="customer", amount=400)
    assert [n["to"] for n in quote_world.sent] == [quote_world.customer, quote_world.provider]
    assert "450.00" in quote_world.sent[0]["body"]


def test_acceptance_tells_the_other_side(quote_world):
    from app.services.service_notifications import notify_quotation_accepted

    booking = SimpleNamespace(id=uuid.uuid4(), booking_number="BK-1")
    notify_quotation_accepted(quote_world.db, quote_world.quotation, by_role="customer", booking=booking)
    notify_quotation_accepted(quote_world.db, quote_world.quotation, by_role="provider", booking=booking)
    assert [n["to"] for n in quote_world.sent] == [quote_world.provider, quote_world.customer]


def test_a_failing_notice_never_breaks_the_quote_step():
    from app.services.service_notifications import notify_quotation_requested

    class Broken:
        def get(self, *_a):
            raise RuntimeError("db down")

    notify_quotation_requested(Broken(), SimpleNamespace(store_id="s", customer_user_id=None, id=1,
                                                          reference="QT", service_id=None))


def test_every_quote_step_announces_itself():
    import app.controllers.service_controller as sc

    assert "notify_quotation_requested" in inspect.getsource(sc.create_quotation_request)
    assert "notify_quotation_offer" in inspect.getsource(sc.send_provider_quotation)
    assert "notify_quotation_offer" in inspect.getsource(sc.counter_quotation)
    assert "notify_quotation_accepted" in inspect.getsource(sc.accept_customer_quotation)


# --- INT-007: review writes drop the cached product --------------------------------

def test_review_writes_invalidate_the_product_cache(monkeypatch):
    import app.core.cache as cache
    from app.controllers import review_controller

    dropped: list[str] = []
    monkeypatch.setattr(cache, "invalidate_catalog_product", dropped.append)
    review_controller.invalidate_product_after_review("prod-1")
    assert dropped == ["prod-1"]

    import app.controllers.admin.commerce as commerce

    assert "invalidate_product_after_review" in inspect.getsource(review_controller.upsert_review)
    assert "invalidate_product_after_review" in inspect.getsource(commerce)


# --- INT-008 / D7: vetted product vendors activate services with a profile ---------

def _store(**overrides):
    from app.models.catalog import Store

    values = dict(id="store-d7", offerings=["products", "services"], verification_status="verified",
                  provider_verification="unverified", provider_reviewed_at=None)
    values.update(overrides)
    return Store(**values)


def test_vetted_product_shop_is_recognised():
    from app.controllers.service_controller import _vetted_product_shop
    from app.models.user import VendorStatus

    owner = SimpleNamespace(vendor_status=VendorStatus.APPROVED)
    assert _vetted_product_shop(_store(), owner) is True
    assert _vetted_product_shop(_store(offerings=["services"]), owner) is False
    assert _vetted_product_shop(_store(verification_status="unverified"), owner) is False
    assert _vetted_product_shop(_store(), SimpleNamespace(vendor_status=VendorStatus.SUSPENDED)) is False


def _apply(store, owner):
    from app.controllers import service_controller as sc

    class Db:
        def scalar(self, _stmt):
            return store

        def scalars(self, _stmt):
            class All:
                def all(self):
                    return self

                def __contains__(self, _v):
                    return True

            return All()

        def commit(self):
            pass

        def refresh(self, _o):
            pass

    payload = SimpleNamespace(headline="Cleaning", bio=None, years_experience=3, category_ids=["c1"],
                              service_areas=["Accra"], location_modes=["at_customer"], credentials=[],
                              portfolio_urls=[])
    return sc.submit_provider_application(Db(), payload, owner)


def test_a_vetted_product_vendor_is_not_reviewed_twice():
    from app.models.user import VendorStatus

    state = _apply(_store(), SimpleNamespace(id=uuid.uuid4(), vendor_status=VendorStatus.APPROVED))
    assert state["verification"] == "verified"
    assert state["can_submit_listings"] is True


def test_a_services_only_applicant_still_waits_for_review():
    from app.models.user import VendorStatus

    state = _apply(_store(offerings=["services"]), SimpleNamespace(id=uuid.uuid4(), vendor_status=VendorStatus.APPROVED))
    assert state["verification"] == "pending"


def test_a_previously_reviewed_shop_goes_back_to_a_reviewer():
    from datetime import UTC, datetime

    from app.models.user import VendorStatus

    store = _store(provider_reviewed_at=datetime.now(UTC), provider_rejection_reason="No portfolio")
    state = _apply(store, SimpleNamespace(id=uuid.uuid4(), vendor_status=VendorStatus.APPROVED))
    assert state["verification"] == "pending"


# --- INT-002: services-only providers appear in store discovery --------------------

def test_a_services_only_store_with_a_live_listing_counts_as_stocked(db, make_user):
    from app.controllers.catalog_controller import _sellable_product_counts
    from app.models.catalog import Store
    from app.models.service import Service

    owner = make_user("vendor")
    store = Store(id=f"st-{uuid.uuid4().hex[:8]}", title="QA Cleaning", slug=f"qa-clean-{uuid.uuid4().hex[:6]}",
                  vendor_user_id=owner.id, offerings=["services"], status="active", is_active=True,
                  image_key="qa")
    db.add(store)
    db.flush()
    db.add(Service(id=f"svc_{uuid.uuid4().hex[:12]}", slug=f"s-{uuid.uuid4().hex[:6]}", store_id=store.id,
                   vendor_user_id=owner.id, title="Deep clean", status="active", base_price=100))
    db.flush()
    assert _sellable_product_counts(db, [store.id]) == {store.id: 1}
