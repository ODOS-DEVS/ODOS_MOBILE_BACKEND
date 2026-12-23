"""Decision D15: bookings have one creation path, and money follows the booking.

BIZ-011/031  accepting a quotation took any start time, three days ago included
BIZ-012      quotation bookings had no payment deadline and skipped the hold cap;
             accepted requests had no deadline either
BIZ-032      parallel accepts of one quote made several bookings
BIZ-033      a GHS 0 quote made a booking nobody could pay
BIZ-029      a paid booking that ended cancelled kept the money
BIZ-030      a payment landing on a cancelled/expired booking was kept
BIZ-034      first vendor-wallet creation raced into a 500
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models.catalog import Store
from app.models.service import Booking, Service, ServiceQuotation
from app.services.service_quotation_service import QuotationError, accept_quotation, send_quotation


@pytest.fixture
def world(db, make_user):
    provider, customer = make_user("vendor"), make_user()
    suffix = uuid.uuid4().hex[:10]
    store = Store(id=f"st_d15_{suffix}", slug=f"d15-{suffix}", title="D15 Works", image_key="k.jpg",
                  vendor_user_id=provider.id, is_active=True)
    store.offerings = ["services"]
    service = Service(id=f"svc_d15_{suffix}", slug=f"d15-{suffix}", store_id=store.id,
                      vendor_user_id=provider.id, title="Rewiring", pricing_model="quote",
                      booking_type="quote", payment_timing="upfront", base_price=0, currency="GHS",
                      status="active", buffer_minutes=0, lead_time_hours=2, max_advance_days=60)
    db.add_all([store, service])
    db.flush()
    return provider, customer, service


def _quote(db, customer, service, *, amount=120.0):
    quotation = ServiceQuotation(reference=f"QTE-{uuid.uuid4().hex[:8]}", service_id=service.id,
                                 store_id=service.store_id, customer_user_id=customer.id,
                                 status="requested", customer_brief="Rewire a three-bedroom house")
    db.add(quotation)
    db.flush()
    send_quotation(db, quotation, amount=amount)
    db.flush()
    return quotation


def _booking(db, service, customer, *, status="pending_payment", paid=0.0, deadline_in=timedelta(minutes=10)):
    booking = Booking(
        booking_number=f"BK{uuid.uuid4().hex[:10].upper()}", service_id=service.id, store_id=service.store_id,
        provider_user_id=service.vendor_user_id, customer_user_id=customer.id, status=status,
        booking_type="instant", currency="GHS", base_amount=250.0, addons_amount=0.0, total_amount=250.0,
        deposit_amount=0.0, amount_paid=paid, commission_rate=0.01, commission_amount=2.5,
        provider_net_amount=247.5, payment_status="paid" if paid else "unpaid",
        payment_deadline_at=datetime.now(UTC) + deadline_in if deadline_in is not None else None,
    )
    db.add(booking)
    db.flush()
    return booking


# --- quotation acceptance goes through the booking rules ---------------------------

def test_a_quote_cannot_be_accepted_for_a_time_in_the_past(db, world):
    _, customer, service = world
    quotation = _quote(db, customer, service)
    with pytest.raises(QuotationError):
        accept_quotation(db, quotation, start_at=datetime.now(UTC) - timedelta(days=3))
    assert quotation.status == "sent"


def test_an_accepted_quote_has_a_payment_deadline(db, world):
    _, customer, service = world
    quotation = _quote(db, customer, service)
    booking = accept_quotation(db, quotation, start_at=datetime.now(UTC) + timedelta(days=2))
    assert booking.status == "pending_payment"
    assert booking.payment_deadline_at is not None
    assert booking.payment_deadline_at <= datetime.now(UTC) + timedelta(minutes=21)


def test_accepting_respects_the_unpaid_hold_cap(db, world):
    _, customer, service = world
    _booking(db, service, customer)
    _booking(db, service, customer)
    quotation = _quote(db, customer, service)
    with pytest.raises(QuotationError, match="waiting for payment"):
        accept_quotation(db, quotation, start_at=datetime.now(UTC) + timedelta(days=2))


def test_a_quote_is_accepted_once(db, world):
    _, customer, service = world
    quotation = _quote(db, customer, service)
    accept_quotation(db, quotation, start_at=datetime.now(UTC) + timedelta(days=2))
    with pytest.raises(QuotationError, match="already accepted"):
        accept_quotation(db, quotation, start_at=datetime.now(UTC) + timedelta(days=3))
    count = db.scalar(select(Booking.id).where(Booking.id == quotation.booking_id))
    assert count is not None


def test_a_zero_quote_is_refused(db, world):
    from pydantic import ValidationError

    from app.schemas.service import QuotationSendWrite

    _, customer, service = world
    with pytest.raises(QuotationError):
        _quote(db, customer, service, amount=0)
    with pytest.raises(ValidationError):
        QuotationSendWrite(amount=0)


def test_a_request_accepted_by_the_provider_gets_a_payment_window(db, world):
    from app.services.service_booking_service import record_status_change

    provider, customer, service = world
    booking = _booking(db, service, customer, status="pending_provider", deadline_in=None)
    record_status_change(db, booking, to_status="pending_payment", actor_role="provider",
                         actor_user_id=provider.id)
    assert booking.payment_deadline_at is not None
    assert booking.payment_deadline_at > datetime.now(UTC) + timedelta(hours=23)


# --- money follows the booking ------------------------------------------------------

def _paid_txn(db, booking, customer, *, status="paid"):
    from app.models import PaymentTransaction

    txn = PaymentTransaction(booking_id=booking.id, user_id=customer.id, provider="simulated",
                             reference=f"BKREF-{uuid.uuid4().hex[:10]}", amount_subunit=25000, status=status,
                             purpose="full")
    db.add(txn)
    db.flush()
    return txn


def _wallet_credit(db, booking):
    from app.models import CustomerWalletTransaction

    return [t for t in db.scalars(select(CustomerWalletTransaction).where(
        CustomerWalletTransaction.kind == "credit_booking_refund")).all()
        if (t.metadata_json or {}).get("booking_id") == str(booking.id)]


def test_cancelling_a_paid_booking_refunds_it(db, world):
    from app.controllers.finance_controller import record_booking_payment_collection
    from app.models.payment import PlatformLedgerEntry
    from app.services.service_booking_service import record_status_change

    _, customer, service = world
    booking = _booking(db, service, customer, status="confirmed", paid=250.0, deadline_in=None)
    txn = _paid_txn(db, booking, customer)
    record_booking_payment_collection(db, booking, txn, processor_fee_amount=0)

    record_status_change(db, booking, to_status="cancelled", actor_role="customer", actor_user_id=customer.id)
    from app.services.booking_refund_service import refund_booking_to_wallet

    assert refund_booking_to_wallet(db, booking, reason="again") == 0.0
    credits = _wallet_credit(db, booking)
    assert [c.amount for c in credits] == [250.0]
    assert booking.payment_status == "refunded"
    kinds = {e.kind: e.amount for e in db.scalars(
        select(PlatformLedgerEntry).where(PlatformLedgerEntry.payment_transaction_id == txn.id)).all()}
    assert kinds["refund_cash_out"] == 250.0
    assert kinds["vendor_liability_reversed"] == kinds["vendor_liability_reserved"]
    assert kinds["platform_commission_reversed"] == kinds["platform_commission_earned"]


def test_a_payment_landing_on_an_expired_booking_is_returned(db, world):
    from app.controllers.booking_payment_controller import apply_verified_booking_payment

    _, customer, service = world
    booking = _booking(db, service, customer, status="expired", deadline_in=timedelta(minutes=-5))
    txn = _paid_txn(db, booking, customer, status="expired")

    apply_verified_booking_payment(db, txn, {"status": "paid", "gateway_response": "ok"})
    apply_verified_booking_payment(db, txn, {"status": "paid", "gateway_response": "ok"})  # replay

    db.refresh(booking)
    assert booking.status == "expired"
    assert booking.payment_status == "refunded"
    assert [c.amount for c in _wallet_credit(db, booking)] == [250.0]


def test_the_sweep_closes_the_open_checkout_with_the_booking(db, world):
    from app.services.service_booking_service import expire_stale_bookings

    _, customer, service = world
    booking = _booking(db, service, customer, deadline_in=timedelta(minutes=-1))
    txn = _paid_txn(db, booking, customer, status="pending")
    expire_stale_bookings(db)
    db.flush()
    db.refresh(txn)
    assert booking.status == "expired"
    assert txn.status == "expired"


def test_first_vendor_wallet_is_created_once(db, make_user):
    from app.controllers.wallet_controller import _lock_vendor_wallet
    from app.models import VendorWallet

    vendor = make_user("vendor")
    first = _lock_vendor_wallet(db, vendor.id)
    second = _lock_vendor_wallet(db, vendor.id)
    assert first.id == second.id
    assert len(db.scalars(select(VendorWallet).where(VendorWallet.vendor_user_id == vendor.id)).all()) == 1


# --- D24: bookings need a real time; quotes are cedis and pesewas ---------------

def test_a_quote_cannot_be_accepted_without_a_time(db, world):
    _, customer, service = world
    quotation = _quote(db, customer, service)
    with pytest.raises(QuotationError):
        accept_quotation(db, quotation, start_at=None)
    assert quotation.status == "sent"


@pytest.mark.parametrize("amount", [0.001, 0.004, 12.345])
def test_a_quote_with_more_than_two_decimals_is_refused(db, world, amount):
    _, customer, service = world
    quotation = ServiceQuotation(reference=f"QTE-{uuid.uuid4().hex[:8]}", service_id=service.id,
                                 store_id=service.store_id, customer_user_id=customer.id,
                                 status="requested", customer_brief="Fix a socket")
    db.add(quotation)
    db.flush()
    with pytest.raises(QuotationError):
        send_quotation(db, quotation, amount=amount)


def test_the_quote_schema_refuses_fractions_of_a_pesewa():
    from pydantic import ValidationError

    from app.schemas.service import QuotationOfferWrite, QuotationSendWrite

    with pytest.raises(ValidationError):
        QuotationSendWrite(amount=0.001)
    with pytest.raises(ValidationError):
        QuotationOfferWrite(amount="80.005")
    assert QuotationSendWrite(amount="80.50").amount == 80.5


def test_a_quote_booking_with_no_start_cannot_be_completed(db, world):
    from app.services.service_booking_service import BookingTransitionError, record_status_change

    _, customer, service = world
    booking = _booking(db, service, customer, status="in_progress", paid=250.0, deadline_in=None)
    booking.booking_type, booking.scheduled_start_at = "quote", None
    with pytest.raises(BookingTransitionError):
        record_status_change(db, booking, to_status="completed", actor_role="provider")


# --- D23: policy-sized refunds on a customer's own late cancellation -------------

def _paid_confirmed(db, service, customer, *, starts_in):
    booking = _booking(db, service, customer, status="confirmed", paid=250.0, deadline_in=None)
    booking.scheduled_start_at = datetime.now(UTC) + starts_in
    # D25: the terms are copied onto the booking when it is made.
    booking.cancellation_free_hours = service.cancellation_free_hours
    booking.cancellation_fee_percent = service.cancellation_fee_percent
    db.flush()
    return booking


def _refund_credits(db, user_id):
    from app.models import CustomerWalletTransaction

    return [t.amount for t in db.scalars(select(CustomerWalletTransaction).where(
        CustomerWalletTransaction.user_id == user_id, CustomerWalletTransaction.kind == "credit_booking_refund"))]


def _provider_fee(db, booking_id):
    from app.models import VendorWalletTransaction

    return [(t.kind, t.amount, t.gross_amount) for t in db.scalars(select(VendorWalletTransaction).where(
        VendorWalletTransaction.booking_id == booking_id))]


def test_a_late_customer_cancel_follows_the_terms(db, world):
    from app.services.service_booking_service import record_status_change

    _, customer, service = world
    service.cancellation_free_hours, service.cancellation_fee_percent = 24, 50
    booking = _paid_confirmed(db, service, customer, starts_in=timedelta(hours=3))
    record_status_change(db, booking, to_status="cancelled", actor_role="customer")
    db.flush()
    assert _refund_credits(db, customer.id) == [125.0]
    assert booking.payment_status == "partially_refunded"
    assert _provider_fee(db, booking.id) == [("booking_cancellation_fee", 123.75, 125.0)]


def test_an_early_customer_cancel_is_refunded_in_full(db, world):
    from app.services.service_booking_service import record_status_change

    _, customer, service = world
    service.cancellation_free_hours, service.cancellation_fee_percent = 24, 50
    booking = _paid_confirmed(db, service, customer, starts_in=timedelta(days=3))
    record_status_change(db, booking, to_status="cancelled", actor_role="customer")
    db.flush()
    assert _refund_credits(db, customer.id) == [250.0]
    assert booking.payment_status == "refunded"
    assert _provider_fee(db, booking.id) == []


def test_a_provider_cancel_always_refunds_in_full(db, world):
    from app.services.service_booking_service import record_status_change

    _, customer, service = world
    service.cancellation_free_hours, service.cancellation_fee_percent = 24, 100
    booking = _paid_confirmed(db, service, customer, starts_in=timedelta(hours=1))
    record_status_change(db, booking, to_status="cancelled", actor_role="provider")
    db.flush()
    assert _refund_credits(db, customer.id) == [250.0]


def test_no_terms_means_a_full_refund(db, world):
    from app.services.service_booking_service import record_status_change

    _, customer, service = world
    booking = _paid_confirmed(db, service, customer, starts_in=timedelta(hours=1))
    record_status_change(db, booking, to_status="cancelled", actor_role="customer")
    db.flush()
    assert _refund_credits(db, customer.id) == [250.0]


# --- D25: terms are fixed at booking time (BIZ-046) ------------------------------

def test_raising_the_terms_after_booking_changes_nothing(db, world):
    from app.services.service_booking_service import record_status_change

    _, customer, service = world
    booking = _paid_confirmed(db, service, customer, starts_in=timedelta(hours=3))
    service.cancellation_free_hours, service.cancellation_fee_percent = 720, 100
    db.flush()
    record_status_change(db, booking, to_status="cancelled", actor_role="customer")
    db.flush()
    assert _refund_credits(db, customer.id) == [250.0]


def test_a_full_keep_is_non_refundable_not_paid(db, world):
    from app.services.service_booking_service import record_status_change

    _, customer, service = world
    service.cancellation_free_hours, service.cancellation_fee_percent = 24, 100
    booking = _paid_confirmed(db, service, customer, starts_in=timedelta(hours=3))
    record_status_change(db, booking, to_status="cancelled", actor_role="customer")
    db.flush()
    assert _refund_credits(db, customer.id) == []
    assert booking.payment_status == "non_refundable"
    assert [k for k, *_ in _provider_fee(db, booking.id)] == ["booking_cancellation_fee"]


def test_new_bookings_copy_the_services_terms():
    import inspect

    from app.services import service_booking_service, service_quotation_service

    for module in (service_booking_service, service_quotation_service):
        assert "cancellation_fee_percent=service.cancellation_fee_percent" in inspect.getsource(module)
