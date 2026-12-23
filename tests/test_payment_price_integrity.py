"""A payment is for what the database says, never what the caller says.

Booking creation already refuses a client-supplied total -- `BookingCreate`
has no amount field at all, so one cannot be sent. These cover the step after
it: opening a checkout.

The property throughout: the charge is read from the booking row. There is no
parameter, header or body field anywhere in this path that a caller could use
to influence what they are billed, and no state in which an unpaid-for slot
can be charged at the wrong figure.
"""

from __future__ import annotations

import inspect
import uuid

import pytest
from fastapi import HTTPException

from app.controllers import booking_payment_controller as ctrl


class _Db:
    """Returns one booking for the locking read the controller performs."""

    def __init__(self, booking):
        self.booking = booking

    def scalar(self, _stmt):
        return self.booking


def _booking(**overrides):
    from types import SimpleNamespace

    fields = {
        "id": uuid.uuid4(),
        "booking_number": "BKG-100001",
        "customer_user_id": uuid.uuid4(),
        "status": "pending_payment",
        "payment_status": "unpaid",
        "total_amount": 1500.0,
        "amount_paid": 0.0,
        "currency": "GHS",
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _user(user_id):
    from types import SimpleNamespace

    return SimpleNamespace(id=user_id)


# --- there is nowhere to put a price --------------------------------------


def test_the_checkout_signature_accepts_no_amount():
    """The strongest form of this guarantee: not "the amount is ignored" but
    "there is no amount to send". A parameter added later would fail here."""
    params = set(inspect.signature(ctrl.create_booking_checkout).parameters)
    for forbidden in ("amount", "total", "total_amount", "price", "amount_subunit"):
        assert forbidden not in params, f"checkout accepts a caller-supplied {forbidden}"


def test_the_booking_create_schema_accepts_no_amount():
    from app.schemas.service import BookingCreate

    payload = BookingCreate.model_validate(
        {"total_amount": 1.0, "base_amount": 1.0, "price": 1.0, "amount_paid": 999.0}
    )
    for forbidden in ("total_amount", "base_amount", "price", "amount_paid"):
        assert not hasattr(payload, forbidden)


# --- the guard on what may be charged -------------------------------------


class TestPayableBookings:
    def test_a_stranger_cannot_open_a_checkout(self):
        """404 rather than 403: confirming the booking exists to someone
        unrelated to it leaks that it exists at all."""
        booking = _booking()
        with pytest.raises(HTTPException) as caught:
            ctrl._load_payable_booking(_Db(booking), booking.id, _user(uuid.uuid4()))
        assert caught.value.status_code == 404

    def test_a_booking_awaiting_the_provider_cannot_be_paid(self):
        """There is nothing to pay until the provider accepts, which is why
        the booking flow no longer opens a checkout on create."""
        booking = _booking(status="pending_provider")
        with pytest.raises(HTTPException) as caught:
            ctrl._load_payable_booking(
                _Db(booking), booking.id, _user(booking.customer_user_id)
            )
        assert caught.value.status_code == 400
        assert "awaiting payment" in caught.value.detail

    def test_an_already_paid_booking_cannot_be_paid_again(self):
        booking = _booking(payment_status="paid")
        with pytest.raises(HTTPException) as caught:
            ctrl._load_payable_booking(
                _Db(booking), booking.id, _user(booking.customer_user_id)
            )
        assert caught.value.status_code == 400
        assert "already been paid" in caught.value.detail

    def test_a_zero_total_cannot_open_a_checkout(self):
        booking = _booking(total_amount=0.0)
        with pytest.raises(HTTPException) as caught:
            ctrl._load_payable_booking(
                _Db(booking), booking.id, _user(booking.customer_user_id)
            )
        assert caught.value.status_code == 400

    def test_a_payable_booking_is_returned_unchanged(self):
        booking = _booking()
        got = ctrl._load_payable_booking(
            _Db(booking), booking.id, _user(booking.customer_user_id)
        )
        assert got is booking
        assert got.total_amount == 1500.0
