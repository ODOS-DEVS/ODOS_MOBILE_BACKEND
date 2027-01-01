"""Standing to offer services, and the gate that depends on it.

Two things were conflated before this. Switching services on marked the store
`pending`, which put a row in the review queue that no vendor had filled in --
an administrator was asked to vouch for a provider who had answered nothing.
And `pending` gated nothing anyway: the flag was written, read, and never
consulted, so an unreviewed shop could put a listing in front of customers
exactly as fast as a checked one.

So: switching on grants a workspace, applying asks for standing, and only
standing lets a listing reach the public. Drafting stays open throughout --
a vendor waiting on a decision should be building, not blocked.

No database. These are decisions, and the fake session below is enough to
reach every one of them.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.controllers.admin.services import decide_provider_application
from app.controllers.service_controller import (
    enable_provider_services,
    provider_services_state,
    set_service_status,
    submit_provider_application,
)
from app.models.catalog import Store
from app.models.service import Service


class _EveryCategoryExists:
    """Stands in for the category-existence lookup.

    `submit_provider_application` asks which of the offered category ids are real. These tests
    are about the application GATE, not the taxonomy, so the answer here is "all of them" --
    `.all()` returns a membership object the controller's `not in` check always satisfies.
    Category validation has its own tests in `test_provider_application_validation.py`.
    """

    def all(self):
        return self

    def __contains__(self, _value):
        return True


class FakeDb:
    """Enough session to answer the two lookups these functions make."""

    def __init__(self, store: Store | None = None, service: Service | None = None):
        self.store = store
        self.service = service
        self.commits = 0

    def scalar(self, _stmt):
        # Both callers that use `scalar` here want the single owned row:
        # the vendor's store, or the service being acted on.
        return self.service if self.service is not None else self.store

    def scalars(self, _stmt):
        """The category-existence lookup `submit_provider_application` makes."""
        return _EveryCategoryExists()

    def get(self, model, _pk):
        return self.store if model is Store else self.service

    def commit(self):
        self.commits += 1

    def refresh(self, _obj):
        pass


def make_store(**overrides) -> Store:
    store = Store(
        id="store_1",
        slug="adom-electricals",
        title="Adom Electricals",
        image_key="stores/adom.jpg",
        vendor_user_id=overrides.pop("vendor_user_id", uuid.uuid4()),
    )
    store.offerings = overrides.pop("offerings", ["products"])
    store.provider_verification = overrides.pop("provider_verification", "unverified")
    store.provider_applied_at = overrides.pop("provider_applied_at", None)
    store.provider_rejection_reason = overrides.pop("provider_rejection_reason", None)
    for key, value in overrides.items():
        setattr(store, key, value)
    return store


def application(**overrides):
    """The payload shape `submit_provider_application` reads."""
    return SimpleNamespace(
        headline=overrides.pop("headline", "Electrical installation and repair"),
        bio=overrides.pop("bio", "Eleven years around Spintex and Tema."),
        years_experience=overrides.pop("years_experience", 11),
        category_ids=overrides.pop("category_ids", ["svccat_electricians"]),
        service_areas=overrides.pop("service_areas", ["Spintex", "Tema"]),
        location_modes=overrides.pop("location_modes", ["customer"]),
        credentials=overrides.pop("credentials", ["NVTI Grade 1"]),
        portfolio_urls=overrides.pop("portfolio_urls", ["https://res.cloudinary.com/odos/image/upload/1.jpg"]),
    )


def user_for(store: Store):
    return SimpleNamespace(id=store.vendor_user_id)


# --- switching on is not the same as applying -----------------------------


def test_switching_services_on_does_not_claim_an_application():
    """The bug this replaces: a store nobody had asked anything appeared in
    the review queue, so approving it meant vouching for a blank."""
    store = make_store()
    state = enable_provider_services(FakeDb(store), user_for(store))

    assert "services" in store.offerings
    assert store.provider_verification == "unverified"
    assert state["applied"] is False
    assert state["can_submit_listings"] is False


def test_switching_on_is_idempotent():
    store = make_store(offerings=["products", "services"])
    enable_provider_services(FakeDb(store), user_for(store))
    assert store.offerings.count("services") == 1


def test_switching_on_never_demotes_a_verified_provider():
    store = make_store(offerings=["products", "services"], provider_verification="verified")
    state = enable_provider_services(FakeDb(store), user_for(store))
    assert store.provider_verification == "verified"
    assert state["can_submit_listings"] is True


def test_a_vendor_without_a_store_cannot_switch_on():
    with pytest.raises(HTTPException) as caught:
        enable_provider_services(FakeDb(None), SimpleNamespace(id=uuid.uuid4()))
    assert caught.value.status_code == 403


# --- applying --------------------------------------------------------------


def test_applying_marks_pending_and_records_when():
    store = make_store(offerings=["products", "services"])
    state = submit_provider_application(FakeDb(store), application(), user_for(store))

    assert store.provider_verification == "pending"
    assert store.provider_applied_at is not None
    assert state["applied"] is True
    assert state["can_submit_listings"] is False


def test_applying_stores_the_answers_on_the_profile():
    """Kept on the store rather than a copy, so what was approved is what the
    public then sees."""
    store = make_store(offerings=["products", "services"])
    submit_provider_application(FakeDb(store), application(), user_for(store))

    assert store.provider_headline == "Electrical installation and repair"
    assert store.provider_years_experience == 11
    assert store.provider_category_ids == ["svccat_electricians"]
    assert store.provider_service_areas == ["Spintex", "Tema"]
    assert store.provider_credentials == ["NVTI Grade 1"]
    assert store.provider_portfolio_urls == ["https://res.cloudinary.com/odos/image/upload/1.jpg"]


def test_applying_requires_services_to_be_switched_on_first():
    store = make_store(offerings=["products"])
    with pytest.raises(HTTPException) as caught:
        submit_provider_application(FakeDb(store), application(), user_for(store))
    assert caught.value.status_code == 400


def test_re_applying_clears_the_previous_refusal():
    """Otherwise a vendor who fixed what was wrong is arguing with a stale
    message while their new answers sit underneath it."""
    store = make_store(
        offerings=["products", "services"],
        provider_verification="unverified",
        provider_rejection_reason="Portfolio photos were unclear.",
    )
    submit_provider_application(FakeDb(store), application(), user_for(store))

    assert store.provider_rejection_reason is None
    assert store.provider_verification == "pending"


def test_an_approved_provider_editing_details_stays_approved():
    """Dropping them to pending would take live listings off the catalogue
    because someone corrected a phone number."""
    store = make_store(offerings=["products", "services"], provider_verification="verified")
    state = submit_provider_application(FakeDb(store), application(), user_for(store))

    assert store.provider_verification == "verified"
    assert state["can_submit_listings"] is True


# --- the gate --------------------------------------------------------------


def make_service(store: Store, status: str = "draft") -> Service:
    service = Service(
        id="svc_1",
        slug="rewiring",
        store_id=store.id,
        title="Fault-finding call-out",
        pricing_model="fixed",
        booking_type="request",
        payment_timing="upfront",
        base_price=120.0,
        currency="GHS",
        status=status,
        buffer_minutes=0,
    )
    service.packages = []
    service.addons = []
    return service


@pytest.mark.parametrize("verification", ["unverified", "pending"])
def test_an_unapproved_provider_cannot_submit_a_listing(verification):
    store = make_store(offerings=["products", "services"], provider_verification=verification)
    service = make_service(store)
    db = FakeDb(store, service)

    with pytest.raises(HTTPException) as caught:
        set_service_status(db, service.id, "pending_review", user_for(store))

    assert caught.value.status_code == 400
    assert service.status == "draft"


def test_a_pending_provider_is_told_to_wait_not_to_apply():
    """Two different situations, two different next actions."""
    store = make_store(offerings=["products", "services"], provider_verification="pending")
    service = make_service(store)
    with pytest.raises(HTTPException) as caught:
        set_service_status(FakeDb(store, service), service.id, "pending_review", user_for(store))
    assert "approve you" in caught.value.detail

    store.provider_verification = "unverified"
    with pytest.raises(HTTPException) as caught:
        set_service_status(FakeDb(store, service), service.id, "pending_review", user_for(store))
    assert "Apply" in caught.value.detail


def test_an_approved_provider_may_submit():
    store = make_store(offerings=["products", "services"], provider_verification="verified")
    service = make_service(store)
    set_service_status(FakeDb(store, service), service.id, "pending_review", user_for(store))
    assert service.status == "pending_review"


@pytest.mark.parametrize("target", ["draft", "archived"])
def test_drafting_and_withdrawing_are_never_gated(target):
    """A vendor waiting on a decision should be building, and must always be
    able to take their own listing down."""
    store = make_store(offerings=["products", "services"], provider_verification="pending")
    service = make_service(store, status="draft")
    set_service_status(FakeDb(store, service), service.id, target, user_for(store))
    assert service.status == target


def test_pausing_a_live_listing_is_never_gated():
    """Pausing is only for a live listing (D24: paused means "paused as
    approved"), and taking a live listing down is never gated."""
    store = make_store(offerings=["products", "services"], provider_verification="pending")
    service = make_service(store, status="active")
    set_service_status(FakeDb(store, service), service.id, "paused", user_for(store))
    assert service.status == "paused"


def test_unpausing_is_gated_too():
    """The loophole: un-pausing skips review entirely, so without this a
    provider whose verification was withdrawn could put a listing back in
    front of customers by pausing and un-pausing it."""
    store = make_store(offerings=["products", "services"], provider_verification="unverified")
    service = make_service(store, status="paused")

    with pytest.raises(HTTPException):
        set_service_status(FakeDb(store, service), service.id, "pending_review", user_for(store))
    assert service.status == "paused"


def test_a_verified_provider_unpausing_goes_straight_back_to_active():
    """Approved once; pausing is the provider's own business, not a
    re-review trigger."""
    store = make_store(offerings=["products", "services"], provider_verification="verified")
    service = make_service(store, status="paused")
    set_service_status(FakeDb(store, service), service.id, "pending_review", user_for(store))
    assert service.status == "active"


def test_a_provider_still_cannot_self_approve():
    store = make_store(offerings=["products", "services"], provider_verification="verified")
    service = make_service(store)
    with pytest.raises(HTTPException) as caught:
        set_service_status(FakeDb(store, service), service.id, "active", user_for(store))
    assert caught.value.status_code == 400


# --- the decision ----------------------------------------------------------


def test_approving_verifies_and_clears_any_old_reason():
    store = make_store(
        provider_verification="pending",
        provider_rejection_reason="Portfolio photos were unclear.",
        provider_applied_at=datetime.now(UTC),
    )
    decide_provider_application(FakeDb(store), store.id, decision="approve", reason=None)

    assert store.provider_verification == "verified"
    assert store.provider_rejection_reason is None


def test_refusing_returns_them_to_unverified_with_the_reason():
    """Not a terminal "rejected" state: their next move is to fix it and
    apply again, and a dead end would make that look like an appeal."""
    store = make_store(provider_verification="pending", provider_applied_at=datetime.now(UTC))
    decide_provider_application(
        FakeDb(store), store.id, decision="reject", reason="  Portfolio photos were unclear.  "
    )

    assert store.provider_verification == "unverified"
    assert store.provider_rejection_reason == "Portfolio photos were unclear."


def test_a_refused_provider_can_apply_again_and_is_pending_once_more():
    store = make_store(offerings=["products", "services"], provider_verification="pending")
    decide_provider_application(FakeDb(store), store.id, decision="reject", reason="Unclear photos.")
    submit_provider_application(FakeDb(store), application(), user_for(store))

    assert store.provider_verification == "pending"
    assert store.provider_rejection_reason is None


def test_deciding_on_a_store_that_is_not_there():
    with pytest.raises(HTTPException) as caught:
        decide_provider_application(FakeDb(None), "store_missing", decision="approve", reason=None)
    assert caught.value.status_code == 404


# --- what the vendor is told ----------------------------------------------


def test_state_distinguishes_never_applied_from_waiting():
    """A store switched on before applications existed sits `pending` with
    nothing behind it. Those vendors must be invited to apply, not left
    waiting on a review that has nothing to read."""
    legacy = make_store(offerings=["products", "services"], provider_verification="pending")
    state = provider_services_state(FakeDb(legacy), user_for(legacy))
    assert state["verification"] == "pending"
    assert state["applied"] is False

    submit_provider_application(FakeDb(legacy), application(), user_for(legacy))
    state = provider_services_state(FakeDb(legacy), user_for(legacy))
    assert state["applied"] is True


def test_state_for_someone_without_a_store():
    state = provider_services_state(FakeDb(None), SimpleNamespace(id=uuid.uuid4()))
    assert state == {
        "has_store": False,
        "services_enabled": False,
        "verification": "unverified",
        "applied": False,
        "applied_at": None,
        "can_submit_listings": False,
        "rejection_reason": None,
        "changes_requested": None,
        "reviewed_at": None,
        "headline": None,
        "bio": None,
        "years_experience": None,
        "category_ids": [],
        "service_areas": [],
        "location_modes": [],
        "credentials": [],
        "portfolio_urls": [],
    }


def test_the_refusal_reason_reaches_the_vendor():
    store = make_store(
        offerings=["products", "services"],
        provider_verification="unverified",
        provider_rejection_reason="Portfolio photos were unclear.",
    )
    state = provider_services_state(FakeDb(store), user_for(store))
    assert state["rejection_reason"] == "Portfolio photos were unclear."
    assert state["can_submit_listings"] is False
