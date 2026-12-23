"""D22: money side effects happen exactly once under parallel requests.

BIZ-040  five parallel cancels of a paid booking credited the wallet five times
BIZ-041  four parallel "work confirmed" taps paid the provider three times

Real threads on separate connections: a row lock is invisible inside one
session, so these commit for real and clean up after themselves.
"""

from __future__ import annotations

import threading
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session

from tests.conftest import TEST_DATABASE_URL, requires_db

pytestmark = requires_db


def _world(session, *, status: str):
    from app.models import User
    from app.models.catalog import Store
    from app.models.service import Booking, Service

    suffix = uuid.uuid4().hex[:10]
    provider = User(full_name="Race Provider", email=f"race-p-{suffix}@example.com", role="vendor")
    customer = User(full_name="Race Customer", email=f"race-c-{suffix}@example.com", role="customer")
    session.add_all([provider, customer])
    session.flush()
    store = Store(id=f"st_race_{suffix}", slug=f"race-{suffix}", title="Race Works", image_key="k.jpg",
                  vendor_user_id=provider.id, is_active=True)
    store.offerings = ["services"]
    service = Service(id=f"svc_race_{suffix}", slug=f"race-{suffix}", store_id=store.id,
                      vendor_user_id=provider.id, title="Cleaning", pricing_model="fixed",
                      booking_type="instant", payment_timing="upfront", base_price=250, currency="GHS",
                      status="active")
    session.add_all([store, service])
    session.flush()
    booking = Booking(
        booking_number=f"BKR{suffix.upper()}", service_id=service.id, store_id=store.id,
        provider_user_id=provider.id, customer_user_id=customer.id, status=status,
        booking_type="instant", currency="GHS", base_amount=250.0, addons_amount=0.0, total_amount=250.0,
        deposit_amount=0.0, amount_paid=250.0, commission_rate=0.01, commission_amount=2.5,
        provider_net_amount=247.5, payment_status="paid",
    )
    session.add(booking)
    session.commit()
    return SimpleNamespace(booking_id=booking.id, customer_id=customer.id, provider_id=provider.id,
                           store_id=store.id, service_id=service.id)


def _cleanup(engine, w) -> None:
    with Session(engine) as s:
        params = {"b": w.booking_id, "c": w.customer_id, "p": w.provider_id, "st": w.store_id, "sv": w.service_id}
        for sql in (
            "DELETE FROM customer_wallet_transactions WHERE user_id = :c",
            "DELETE FROM customer_wallets WHERE user_id = :c",
            "DELETE FROM vendor_wallet_transactions WHERE vendor_user_id = :p",
            "DELETE FROM vendor_wallets WHERE vendor_user_id = :p",
            "DELETE FROM notification_events WHERE user_id IN (:c, :p)",
            "DELETE FROM booking_status_events WHERE booking_id = :b",
            "DELETE FROM bookings WHERE id = :b",
            "DELETE FROM services WHERE id = :sv",
            "DELETE FROM stores WHERE id = :st",
            "DELETE FROM users WHERE id IN (:c, :p)",
        ):
            try:
                s.execute(text(sql), params)
                s.commit()
            except Exception:
                s.rollback()


def _race(engine, n, action):
    barrier = threading.Barrier(n)
    results: list[str] = []

    def run():
        with Session(engine) as session:
            try:
                barrier.wait(timeout=10)
                action(session)
                results.append("ok")
            except Exception as exc:  # noqa: BLE001 - surfaced in the assertion
                results.append(type(exc).__name__)
                session.rollback()

    threads = [threading.Thread(target=run) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return results


@pytest.fixture
def race_engine():
    eng = create_engine(TEST_DATABASE_URL, future=True, pool_size=10)
    yield eng
    eng.dispose()


def test_parallel_cancels_refund_a_paid_booking_once(race_engine):
    engine = race_engine
    from app.controllers.service_controller import transition_booking
    from app.models import CustomerWallet, CustomerWalletTransaction, User

    with Session(engine) as setup:
        w = _world(setup, status="confirmed")
    try:
        def cancel(session):
            user = session.get(User, w.customer_id)
            transition_booking(session, w.booking_id, SimpleNamespace(to_status="cancelled", note="race"), user)

        results = _race(engine, 5, cancel)
        assert results.count("ok") >= 1, results
        with Session(engine) as check:
            credits = check.scalar(select(func.count()).select_from(CustomerWalletTransaction).where(
                CustomerWalletTransaction.user_id == w.customer_id,
                CustomerWalletTransaction.kind == "credit_booking_refund"))
            balance = check.scalar(select(CustomerWallet.available_balance).where(
                CustomerWallet.user_id == w.customer_id))
        assert credits == 1, results
        assert balance == 250.0
    finally:
        _cleanup(engine, w)


def test_parallel_confirmations_pay_the_provider_once(race_engine):
    engine = race_engine
    from app.controllers.service_controller import confirm_booking_work
    from app.models import User, VendorWallet, VendorWalletTransaction

    with Session(engine) as setup:
        w = _world(setup, status="completed")
    try:
        def confirm(session):
            user = session.get(User, w.customer_id)
            confirm_booking_work(session, w.booking_id, user)

        results = _race(engine, 4, confirm)
        with Session(engine) as check:
            earnings = check.scalar(select(func.count()).select_from(VendorWalletTransaction).where(
                VendorWalletTransaction.booking_id == w.booking_id,
                VendorWalletTransaction.kind == "booking_earning"))
            balance = check.scalar(select(VendorWallet.available_balance).where(
                VendorWallet.vendor_user_id == w.provider_id))
        assert earnings == 1, results
        assert balance == 247.5
    finally:
        _cleanup(engine, w)


def test_the_database_refuses_a_second_credit_for_one_event(db, make_user):
    """The floor under the locks: a second row with the same key fails."""
    from sqlalchemy.exc import IntegrityError

    from app.models import VendorWallet, VendorWalletTransaction

    vendor = make_user("vendor")
    wallet = VendorWallet(vendor_user_id=vendor.id, available_balance=0.0)
    db.add(wallet)
    db.flush()
    for _ in range(2):
        db.add(VendorWalletTransaction(wallet_id=wallet.id, vendor_user_id=vendor.id, kind="booking_earning",
                                       idempotency_key="booking_earning:test-key", title="x", amount=1.0,
                                       balance_after=1.0))
    with pytest.raises(IntegrityError):
        db.flush()
