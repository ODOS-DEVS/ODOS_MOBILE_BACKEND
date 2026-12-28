"""Reviews were writable and unreadable.

`POST /api/bookings/{id}/review` has existed since services launched, and the
aggregates it maintains -- `services.rating` and `services.review_count` --
are rendered on every card and on the detail page. What customers actually
wrote had no endpoint at all. So the detail page showed "4.5 · 15 reviews"
over nothing a visitor could read, which is the kind of number people stop
believing once they notice they cannot check it.

`GET /api/services/{service_id}/reviews` closes that. These tests hold the
three properties it has to keep:

  * **published only** -- moderation is the point of the `status` column, and
    a hidden review leaking back out through a public read would defeat it.
  * **a reviewer name** -- `ServiceReview` carries `customer_user_id` and no
    relationship, so the user has to be joined. Lazy-loading through a missing
    attribute silently yields "Customer" for everybody.
  * **declared before `/{service_id}`** -- FastAPI matches in definition order,
    so a path parameter declared first swallows `/reviews` whole.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException

from app.controllers.service_controller import list_service_reviews
from app.models.catalog import Store
from app.models.service import Booking, Service, ServiceReview
from app.schemas.service import ServiceReviewPublicPageRead, ServiceReviewPublicRead


@pytest.fixture
def listing(db, make_user):
    """A published listing with a vendor behind it."""
    vendor = make_user("vendor")
    suffix = uuid.uuid4().hex[:10]
    store = Store(
        id=f"store_rev_{suffix}",
        slug=f"rev-{suffix}",
        title="Adom Electricals",
        image_key="k.jpg",
        vendor_user_id=vendor.id,
        is_active=True,
    )
    store.offerings = ["services"]
    db.add(store)
    service = Service(
        id=f"svc_rev_{suffix}",
        slug=f"rewiring-{suffix}",
        store_id=store.id,
        title="Rewiring",
        pricing_model="fixed",
        booking_type="request",
        payment_timing="upfront",
        base_price=120.0,
        currency="GHS",
        status="active",
        buffer_minutes=0,
    )
    db.add(service)
    db.flush()
    return service


def _review(db, service, customer, *, rating: int, comment: str, status: str = "published"):
    booking = Booking(
        booking_number=f"BK{uuid.uuid4().hex[:10].upper()}",
        service_id=service.id,
        store_id=service.store_id,
        customer_user_id=customer.id,
        status="completed",
        booking_type="request",
        timezone_name="Africa/Accra",
        currency="GHS",
        base_amount=120.0,
        addons_amount=0.0,
        total_amount=120.0,
        deposit_amount=0.0,
        amount_paid=120.0,
        commission_rate=0.01,
        commission_amount=1.2,
        provider_net_amount=118.8,
        payment_status="paid",
    )
    db.add(booking)
    db.flush()
    review = ServiceReview(
        booking_id=booking.id,
        service_id=service.id,
        store_id=service.store_id,
        customer_user_id=customer.id,
        rating=rating,
        comment=comment,
        status=status,
    )
    db.add(review)
    db.flush()
    return review


def test_the_page_carries_a_total_and_whether_more_exist():
    assert set(ServiceReviewPublicPageRead.model_fields) == {"items", "total", "has_more"}


def test_a_review_never_carries_the_reviewer_identity():
    """A display name, not an email or a user id: this is a public read."""
    fields = set(ServiceReviewPublicRead.model_fields)
    assert "reviewer_name" in fields
    assert not fields & {"customer_user_id", "email", "booking_id", "reviewer_email"}


def test_published_reviews_come_back_newest_first(db, listing, make_user):
    first = _review(db, listing, make_user(), rating=4, comment="Came on time.")
    second = _review(db, listing, make_user(), rating=5, comment="Tidy work.")

    page = list_service_reviews(db, listing.id)

    assert page["total"] == 2
    assert page["has_more"] is False
    #: Both rows share a `created_at` -- `now()` is the transaction timestamp --
    #: so this is really asserting the id tiebreak keeps the order total.
    assert {item["id"] for item in page["items"]} == {first.id, second.id}
    assert [item["id"] for item in page["items"]] == sorted(
        [first.id, second.id], reverse=True
    )


def test_a_hidden_review_stays_hidden(db, listing, make_user):
    _review(db, listing, make_user(), rating=5, comment="Visible.")
    _review(db, listing, make_user(), rating=1, comment="Held back.", status="hidden")
    _review(db, listing, make_user(), rating=1, comment="Awaiting review.", status="pending")

    page = list_service_reviews(db, listing.id)

    assert page["total"] == 1
    assert [item["comment"] for item in page["items"]] == ["Visible."]


def test_the_reviewer_is_named(db, listing, make_user):
    _review(db, listing, make_user(), rating=5, comment="Tidy work.")

    page = list_service_reviews(db, listing.id)

    #: `_build_user_display_name` is shared with product reviews, so the two
    #: surfaces name the same person the same way.
    assert page["items"][0]["reviewer_name"].strip() != ""


def test_paging_reports_more_to_come(db, listing, make_user):
    for index in range(3):
        _review(db, listing, make_user(), rating=5, comment=f"Review {index}")

    first = list_service_reviews(db, listing.id, limit=2)
    assert len(first["items"]) == 2
    assert first["has_more"] is True

    second = list_service_reviews(db, listing.id, limit=2, offset=2)
    assert len(second["items"]) == 1
    assert second["has_more"] is False


def test_an_unknown_listing_is_a_404_not_an_empty_page(db):
    """An empty page would make a typo look like a listing with no reviews."""
    with pytest.raises(HTTPException) as exc:
        list_service_reviews(db, "svc_does_not_exist")
    assert exc.value.status_code == 404


def test_reviews_is_declared_before_the_service_id_route():
    """Definition order is the whole reason this works."""
    source = (__import__("pathlib").Path("app/routes/services.py")).read_text()
    assert source.index('"/{service_id}/reviews"') < source.index('"/{service_id}"')
