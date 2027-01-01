"""Bookings and quotes keep to their times and prices, and both sides hear how they end."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time, timedelta

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from test_provider_projects import _service, _store

from app.controllers import booking_payment_controller as payments
from app.controllers.chat_controller import ensure_booking_chat_thread
from app.controllers.service_controller import (
    accept_customer_quotation,
    counter_quotation,
    create_customer_booking,
    create_quotation_request,
    create_service_review,
    decline_customer_quotation,
    get_service_slots,
    list_provider_bookings,
    replace_availability_rules,
    send_provider_quotation,
    transition_booking,
)
from app.models import NotificationEvent, PaymentTransaction, UserBlock
from app.models.service import Booking, ServiceAddon, ServiceAvailabilityRule
from app.models.user import VendorStatus
from app.schemas.service import (
    AvailabilityExceptionWrite,
    AvailabilityRuleWrite,
    BookingCreate,
    BookingTransitionRequest,
    ProjectWrite,
    QuotationAcceptWrite,
    QuotationOfferWrite,
    QuotationRequestWrite,
    QuotationSendWrite,
    ServicePackageWrite,
    ServiceReviewWrite,
    TeamMemberWrite,
)
from app.services.service_booking_service import expire_overdue_bookings
from app.services.service_notifications import notify_booking_expired
from app.services.service_quotation_service import can_accept


@pytest.fixture
def work(db, make_user):
    vendor, customer = make_user(role="vendor"), make_user()
    store = _store(db, vendor)
    service = _service(db, store, "Tiling")
    service.vendor_user_id = vendor.id
    service.booking_type, service.payment_timing, service.base_price = "request", "upfront", 80.0
    service.location_modes, service.duration_minutes = ["provider"], None
    service.lead_time_hours, service.max_advance_days = 0, 60
    db.flush()
    return vendor, customer, service


def _booking(db, work, status="pending_provider", hours=48.0, **extra):
    vendor, customer, service = work
    row = Booking(
        booking_number=f"BK{uuid.uuid4().hex[:10].upper()}",
        service_id=service.id, store_id=service.store_id, provider_user_id=vendor.id, customer_user_id=customer.id,
        status=status, booking_type=service.booking_type, currency="GHS",
        base_amount=80.0, total_amount=80.0, commission_rate=0.01, commission_amount=0.8, provider_net_amount=79.2,
        scheduled_start_at=datetime.now(UTC) + timedelta(hours=hours) if hours is not None else None,
        **{"amount_paid": 0.0, "payment_status": "unpaid", **extra},
    )
    db.add(row)
    db.flush()
    return row


def _move(db, booking, to, who):
    return transition_booking(db, booking.id, BookingTransitionRequest(to_status=to), who)


def _told(db, user):
    return db.scalars(select(NotificationEvent.title).where(NotificationEvent.user_id == user.id)).all()


def _refused(status, call, words=""):
    with pytest.raises(HTTPException) as refusal:
        call()
    assert refusal.value.status_code == status
    assert words in refusal.value.detail


# --- Times ---


def test_a_request_whose_time_has_passed_cannot_be_accepted(db, work):
    row = _booking(db, work, hours=-1)
    _refused(400, lambda: _move(db, row, "pending_payment", work[0]), "has passed")
    assert _move(db, row, "declined", work[0]).status == "declined"


def test_payment_closes_before_the_work_starts(db, work):
    soon = _move(db, _booking(db, work, hours=3), "pending_payment", work[0])
    assert soon.payment_deadline_at == soon.scheduled_start_at
    later = _move(db, _booking(db, work, hours=72), "pending_payment", work[0])
    assert later.payment_deadline_at < later.scheduled_start_at


def test_work_cannot_be_started_days_early(db, work):
    row = _booking(db, work, "confirmed", hours=72, amount_paid=80.0, payment_status="paid")
    _refused(400, lambda: _move(db, row, "in_progress", work[0]), "too early")
    row.scheduled_start_at = datetime.now(UTC) + timedelta(hours=2)
    db.flush()
    assert _move(db, row, "in_progress", work[0]).status == "in_progress"
    assert "Work has started" in _told(db, work[1])


def test_unanswered_and_unpaid_bookings_close_and_both_sides_are_told(db, work):
    vendor, customer, _ = work
    past = datetime.now(UTC) - timedelta(hours=1)
    missed = _booking(db, work, hours=-1)
    undated = _booking(db, work, hours=None, preferred_date=date.today() - timedelta(days=2))
    unpaid = _booking(db, work, "pending_payment", hours=24, payment_deadline_at=past)
    waiting = _booking(db, work, hours=24)
    closed = expire_overdue_bookings(db)
    assert {missed.id, undated.id, unpaid.id} <= {row.id for row in closed}
    assert waiting.status == "pending_provider"
    for row in (missed, unpaid):
        notify_booking_expired(db, row)
    assert _told(db, customer).count("Booking expired") == 2
    assert _told(db, vendor).count("Booking expired") == 2


def test_overlapping_hours_are_refused_and_old_ones_offer_each_time_once(db, work):
    vendor, _, service = work
    service.duration_minutes = 60
    day = datetime.now(UTC).date() + timedelta(days=7)
    rule = lambda a, b: AvailabilityRuleWrite(weekday=day.weekday(), start_time=time(a), end_time=time(b))  # noqa: E731
    _refused(400, lambda: replace_availability_rules(db, service.id, [rule(9, 12), rule(11, 15)], vendor), "overlap")
    for a, b in ((9, 12), (11, 13)):
        db.add(ServiceAvailabilityRule(service_id=service.id, weekday=day.weekday(), start_time=time(a), end_time=time(b)))
    db.flush()
    starts = [slot.start_at for slot in get_service_slots(db, service.id, day=day)]
    assert len(starts) == len(set(starts)) == 7


def test_hours_sent_with_an_offset_are_read_as_the_shops_own():
    rule = AvailabilityRuleWrite.model_validate({"weekday": 0, "start_time": "09:00Z", "end_time": "12:00"})
    assert (rule.start_time, rule.end_time) == (time(9), time(12))


def test_an_extra_taken_twice_needs_twice_the_time(db, work):
    vendor, _, service = work
    service.duration_minutes = 60
    day = datetime.now(UTC).date() + timedelta(days=7)
    extra = ServiceAddon(service_id=service.id, slug="x", title="Extra", price=5, duration_minutes=60, max_quantity=3)
    db.add_all([extra, ServiceAvailabilityRule(service_id=service.id, weekday=day.weekday(), start_time=time(9), end_time=time(12))])
    db.flush()
    db.refresh(service)
    once, twice = (get_service_slots(db, service.id, day=day, addon_ids=[str(extra.id)] * n) for n in (1, 2))
    assert (len(once), len(twice)) == (3, 1)


def test_a_day_that_has_gone_cannot_be_asked_for(db, work):
    _, customer, service = work
    gone = date.today() - timedelta(days=2)
    _refused(400, lambda: create_customer_booking(db, service.id, BookingCreate(preferred_date=gone, location_mode="provider"), customer), "today on")
    _refused(400, lambda: create_quotation_request(db, service.id, QuotationRequestWrite(brief="Two rooms to tile", preferred_date=gone), customer), "today on")


# --- Money ---


def test_a_short_payment_confirms_nothing(db, work, monkeypatch):
    row = _booking(db, work, "pending_payment")
    paid = PaymentTransaction(
        booking_id=row.id, user_id=work[1].id, provider="kutanapay", reference=f"odos-{uuid.uuid4().hex}",
        currency="GHS", amount_subunit=8000, status="pending", purpose="full", provider_transaction_id="chk",
    )
    db.add(paid)
    db.flush()
    from app.services import kutanapay_service

    monkeypatch.setattr(kutanapay_service, "get_checkout", lambda _id: {"status": "paid", "amount": 1.0})
    answer = payments.verify_booking_payment(db, paid)
    assert answer["paid"] is False and paid.status == "failed"
    assert (row.status, row.amount_paid) == ("pending_payment", 0)

    paid.status = "pending"
    monkeypatch.setattr(kutanapay_service, "get_checkout", lambda _id: {"status": "paid", "amount": "80.00"})
    assert payments.verify_booking_payment(db, paid)["paid"] is True
    assert row.status == "confirmed"

    for later in ({"status": "failed"}, {"status": "pending"}, {"status": "paid", "amount": 5}):
        monkeypatch.setattr(kutanapay_service, "get_checkout", lambda _id, said=later: said)
        assert payments.verify_booking_payment(db, paid)["paid"] is True
        assert (paid.status, row.status) == ("paid", "confirmed")


# --- Quotes ---


def _asked(db, work):
    return create_quotation_request(db, work[2].id, QuotationRequestWrite(brief="Two rooms to tile"), work[1])


def test_only_the_price_on_screen_can_be_accepted(db, work):
    vendor, customer, _ = work
    quote = _asked(db, work)
    send_provider_quotation(db, quote.id, QuotationSendWrite(amount=300), vendor)
    start = datetime.now(UTC) + timedelta(days=3)
    _refused(409, lambda: accept_customer_quotation(db, quote.id, QuotationAcceptWrite(start_at=start, amount=200), customer), "GH₵300.00")
    booking = accept_customer_quotation(db, quote.id, QuotationAcceptWrite(start_at=start, amount=300), customer)
    assert (booking.total_amount, booking.location_mode) == (300, "provider")


def test_a_price_the_customer_named_first_can_be_accepted(db, work):
    quote = _asked(db, work)
    counter_quotation(db, quote.id, QuotationOfferWrite(amount=150), work[1])
    start = datetime.now(UTC) + timedelta(days=3)
    assert accept_customer_quotation(db, quote.id, QuotationAcceptWrite(start_at=start), work[0]).total_amount == 150


def test_an_expired_quote_is_not_offered_to_accept(db, work):
    quote = _asked(db, work)
    send_provider_quotation(db, quote.id, QuotationSendWrite(amount=300), work[0])
    quote.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    db.flush()
    assert not can_accept(quote, actor_role="customer")
    _refused(400, lambda: accept_customer_quotation(db, quote.id, QuotationAcceptWrite(), work[1]), "expired")
    _refused(400, lambda: counter_quotation(db, quote.id, QuotationOfferWrite(amount=200), work[1]), "expired")
    counter_quotation(db, quote.id, QuotationOfferWrite(amount=250), work[0])
    assert can_accept(quote, actor_role="customer")


def test_turning_a_quote_down_tells_the_other_side(db, work):
    decline_customer_quotation(db, _asked(db, work).id, work[0])
    assert "Quote closed" in _told(db, work[1])
    decline_customer_quotation(db, _asked(db, work).id, work[1])
    assert "Quote closed" in _told(db, work[0])


def test_nobody_quotes_themselves_and_blocked_people_cannot_ask(db, work):
    vendor, customer, service = work
    brief = QuotationRequestWrite(brief="Two rooms to tile")
    _refused(400, lambda: create_quotation_request(db, service.id, brief, vendor), "your own")
    quote = _asked(db, work)
    db.add(UserBlock(blocker_user_id=vendor.id, blocked_user_id=customer.id, known_as="Ama"))
    db.flush()
    _refused(403, lambda: counter_quotation(db, quote.id, QuotationOfferWrite(amount=5, message="You again"), customer))
    _refused(403, lambda: create_quotation_request(db, service.id, brief, customer))
    ask = BookingCreate(preferred_date=date.today() + timedelta(days=2), location_mode="provider")
    _refused(403, lambda: create_customer_booking(db, service.id, ask, customer))


# --- The provider's side ---


def test_a_free_booking_reaches_the_other_side(db, work):
    vendor, customer, service = work
    service.payment_timing, service.base_price = "free", 0
    db.flush()
    ask = lambda n: BookingCreate(preferred_date=date.today() + timedelta(days=n), location_mode="provider")  # noqa: E731
    asked = create_customer_booking(db, service.id, ask(2), customer)
    _move(db, asked, "confirmed", vendor)
    assert "Booking confirmed" in _told(db, customer)
    service.booking_type = "instant"
    db.flush()
    assert create_customer_booking(db, service.id, ask(3), customer).status == "confirmed"
    assert "New booking" in _told(db, vendor)


def test_open_work_is_listed_before_old_work(db, work):
    for days in range(1, 4):
        _booking(db, work, "completed", hours=-24 * days)
    later, sooner = _booking(db, work, hours=60), _booking(db, work, hours=20)
    listed = [row.id for row in list_provider_bookings(db, work[0], limit=2)]
    assert listed == [sooner.id, later.id]


def test_one_review_and_the_provider_hears_of_it(db, work):
    row = _booking(db, work, "completed", hours=-5)
    create_service_review(db, row.id, ServiceReviewWrite(rating=4), work[1])
    _refused(400, lambda: create_service_review(db, row.id, ServiceReviewWrite(rating=1), work[1]), "already")
    assert "New review" in _told(db, work[0])


def test_forms_refuse_blank_names_and_prices_nobody_can_pay():
    for make in (
        lambda: TeamMemberWrite(full_name="   "),
        lambda: ServicePackageWrite(title="  ", price=5),
        lambda: ServicePackageWrite(title="Basic", price=1e200),
        lambda: ServicePackageWrite(title="Basic", price=0.005),
        lambda: QuotationRequestWrite(brief=" " * 20),
        lambda: ProjectWrite(title="  "),
        lambda: ProjectWrite(title="Hall curtains", completed_on=date.today() + timedelta(days=9)),
        lambda: AvailabilityExceptionWrite(exception_date=date.today(), is_available=True, start_time=time(15)),
        lambda: AvailabilityExceptionWrite(exception_date=date.today(), is_available=True, start_time=time(15), end_time=time(9)),
    ):
        with pytest.raises(ValidationError):
            make()
    assert ServicePackageWrite(title="Free chat", price=0).price == 0


def test_a_provider_can_write_first_only_to_someone_who_booked(db, work, make_user):
    vendor, customer, service = work
    vendor.vendor_status = VendorStatus.APPROVED
    row = _booking(db, work)
    thread = ensure_booking_chat_thread(db, vendor, row.id)
    assert (thread.customer_user_id, thread.service.title) == (customer.id, service.title)
    assert ensure_booking_chat_thread(db, vendor, row.id).id == thread.id
    for outsider in (customer, make_user(role="vendor")):
        _refused(404, lambda who=outsider: ensure_booking_chat_thread(db, who, row.id))
