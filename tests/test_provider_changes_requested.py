"""Asking a provider for one more thing, instead of refusing them.

A review queue with two answers forces every incomplete application into a
refusal. Most are not bad applications -- the certificate is a photograph of a
photograph, the portfolio is three stock images -- and a refusal both reads as
a verdict and costs the vendor their standing while they retake one picture.

The property under test throughout: `changes_requested` keeps the application
*open*. It is not a rejection wearing a softer word, and the two messages a
reviewer can send never appear at once.

No database. These are decisions, and the fake session is enough to reach
every one of them.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.controllers.admin.services import (
    decide_provider_application,
    set_provider_verification,
)
from app.controllers.service_controller import (
    provider_services_state,
    submit_provider_application,
)
from app.models.catalog import Store
from app.schemas.service import ProviderApplicationDecision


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
    def __init__(self, store: Store | None = None):
        self.store = store
        self.commits = 0

    def scalar(self, _stmt):
        return self.store

    def scalars(self, _stmt):
        """The category-existence lookup `submit_provider_application` makes."""
        return _EveryCategoryExists()

    def get(self, _model, _pk):
        return self.store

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
    store.offerings = overrides.pop("offerings", ["products", "services"])
    store.provider_verification = overrides.pop("provider_verification", "pending")
    store.provider_applied_at = overrides.pop("provider_applied_at", datetime.now(UTC))
    store.provider_rejection_reason = overrides.pop("provider_rejection_reason", None)
    store.provider_changes_requested = overrides.pop("provider_changes_requested", None)
    store.provider_reviewed_at = overrides.pop("provider_reviewed_at", None)
    for key, value in overrides.items():
        setattr(store, key, value)
    return store


def application(**overrides):
    return SimpleNamespace(
        headline=overrides.pop("headline", "Electrical installation and repair"),
        bio=overrides.pop("bio", "Eleven years around Spintex and Tema."),
        years_experience=overrides.pop("years_experience", 11),
        category_ids=overrides.pop("category_ids", ["svccat_electricians"]),
        service_areas=overrides.pop("service_areas", ["Spintex"]),
        location_modes=overrides.pop("location_modes", ["customer"]),
        credentials=overrides.pop("credentials", ["NVTI Grade 1"]),
        portfolio_urls=overrides.pop("portfolio_urls", ["https://res.cloudinary.com/odos/image/upload/1.jpg"]),
    )


def user_for(store: Store):
    return SimpleNamespace(id=store.vendor_user_id)


# --- the third answer ------------------------------------------------------


class TestRequestingChanges:
    def test_leaves_the_application_open_rather_than_refusing_it(self):
        store = make_store()
        decide_provider_application(
            FakeDb(store),
            store.id,
            decision="request_changes",
            reason="Send a clearer photo of your NVTI certificate.",
        )

        assert store.provider_verification == "changes_requested"
        assert (
            store.provider_changes_requested
            == "Send a clearer photo of your NVTI certificate."
        )

    def test_is_not_a_refusal(self):
        """The whole point. A request must never populate the rejection
        message, or the vendor reads "no" when they were asked a question."""
        store = make_store()
        decide_provider_application(
            FakeDb(store), store.id, decision="request_changes", reason="Clearer photo."
        )

        assert store.provider_rejection_reason is None
        assert store.provider_verification != "unverified"

    def test_does_not_let_the_vendor_publish_in_the_meantime(self):
        store = make_store(provider_verification="changes_requested")
        state = provider_services_state(FakeDb(store), user_for(store))
        assert state["can_submit_listings"] is False

    def test_records_when_a_reviewer_last_looked(self):
        store = make_store()
        decide_provider_application(
            FakeDb(store), store.id, decision="request_changes", reason="Clearer photo."
        )
        assert store.provider_reviewed_at is not None


# --- only one message at a time -------------------------------------------


class TestTheTwoMessagesNeverCollide:
    def test_refusing_clears_a_previous_request(self):
        store = make_store(
            provider_verification="changes_requested",
            provider_changes_requested="Send a clearer certificate.",
        )
        decide_provider_application(
            FakeDb(store), store.id, decision="reject", reason="Not an electrician."
        )

        assert store.provider_rejection_reason == "Not an electrician."
        assert store.provider_changes_requested is None

    def test_requesting_changes_clears_a_previous_refusal(self):
        store = make_store(
            provider_verification="unverified",
            provider_rejection_reason="Portfolio was unclear.",
        )
        decide_provider_application(
            FakeDb(store), store.id, decision="request_changes", reason="Two more photos."
        )

        assert store.provider_changes_requested == "Two more photos."
        assert store.provider_rejection_reason is None

    def test_approving_clears_both(self):
        store = make_store(
            provider_verification="changes_requested",
            provider_changes_requested="Send a clearer certificate.",
            provider_rejection_reason="An older refusal.",
        )
        decide_provider_application(
            FakeDb(store), store.id, decision="approve", reason=None
        )

        assert store.provider_verification == "verified"
        assert store.provider_changes_requested is None
        assert store.provider_rejection_reason is None


# --- answering the request -------------------------------------------------


class TestResubmitting:
    def test_returns_the_application_to_the_queue(self):
        store = make_store(
            provider_verification="changes_requested",
            provider_changes_requested="Send a clearer certificate.",
        )
        submit_provider_application(FakeDb(store), application(), user_for(store))

        assert store.provider_verification == "pending"

    def test_clears_the_request_it_answers(self):
        """Leaving it would show the vendor a demand they have already met."""
        store = make_store(
            provider_verification="changes_requested",
            provider_changes_requested="Send a clearer certificate.",
        )
        submit_provider_application(FakeDb(store), application(), user_for(store))

        assert store.provider_changes_requested is None

    def test_an_already_verified_provider_editing_details_stays_verified(self):
        store = make_store(provider_verification="verified")
        submit_provider_application(FakeDb(store), application(), user_for(store))
        assert store.provider_verification == "verified"


# --- what the vendor is told ----------------------------------------------


class TestProviderState:
    def test_carries_the_request_separately_from_a_refusal(self):
        store = make_store(
            provider_verification="changes_requested",
            provider_changes_requested="Send a clearer certificate.",
        )
        state = provider_services_state(FakeDb(store), user_for(store))

        assert state["verification"] == "changes_requested"
        assert state["changes_requested"] == "Send a clearer certificate."
        assert state["rejection_reason"] is None


# --- the decision payload --------------------------------------------------


class TestDecisionSchema:
    def test_accepts_the_new_three_way_decision(self):
        assert (
            ProviderApplicationDecision(
                decision="request_changes", reason="Clearer photo."
            ).resolved_decision
            == "request_changes"
        )

    def test_still_accepts_the_legacy_boolean(self):
        """Clients written before this existed must keep working."""
        assert ProviderApplicationDecision(approved=True).resolved_decision == "approve"
        assert (
            ProviderApplicationDecision(approved=False, reason="No.").resolved_decision
            == "reject"
        )

    def test_requires_something_a_vendor_can_act_on(self):
        with pytest.raises(ValidationError):
            ProviderApplicationDecision(decision="request_changes")
        with pytest.raises(ValidationError):
            ProviderApplicationDecision(decision="reject")

    def test_an_approval_needs_no_reason(self):
        assert ProviderApplicationDecision(decision="approve").reason is None

    def test_refuses_a_contradictory_payload(self):
        """`decision` and `approved` disagreeing is a client bug, not a
        decision. Picking one silently would act on a guess."""
        with pytest.raises(ValidationError):
            ProviderApplicationDecision(decision="approve", approved=False)

    def test_refuses_an_unknown_decision(self):
        with pytest.raises(ValidationError):
            ProviderApplicationDecision(decision="maybe", reason="Hmm.")

    def test_refuses_an_empty_payload(self):
        with pytest.raises(ValidationError):
            ProviderApplicationDecision()


# --- the direct verification flag -----------------------------------------


class TestDirectVerification:
    def test_accepts_the_new_state(self):
        store = make_store()
        set_provider_verification(FakeDb(store), store.id, "changes_requested")
        assert store.provider_verification == "changes_requested"

    def test_still_refuses_nonsense(self):
        store = make_store()
        with pytest.raises(HTTPException) as caught:
            set_provider_verification(FakeDb(store), store.id, "probably")
        assert caught.value.status_code == 400

    def test_clears_stale_messages_when_moving_someone_forward(self):
        """This endpoint carries no message of its own, so leaving an old one
        would show a verified provider a refusal they have been moved past."""
        store = make_store(
            provider_verification="unverified",
            provider_rejection_reason="An older refusal.",
            provider_changes_requested="An older request.",
        )
        set_provider_verification(FakeDb(store), store.id, "verified")

        assert store.provider_rejection_reason is None
        assert store.provider_changes_requested is None
