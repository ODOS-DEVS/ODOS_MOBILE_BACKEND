"""Money and agreed prices are spent once, whatever arrives twice or out of order."""

from __future__ import annotations

import json
import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from test_provider_projects import _store

import app.controllers.customer_wallet_controller as wallets
import app.controllers.payment_controller as payments
from app.controllers import negotiation_controller as haggling
from app.controllers import wallet_controller as vendor_wallets
from app.controllers.finance_controller import get_or_create_platform_treasury_account
from app.models import (
    CustomerWallet,
    CustomerWalletTopUp,
    CustomerWalletTransaction,
    LoyaltyAccount,
    Order,
    OrderItem,
    OrderRefund,
    PaymentTransaction,
    PaymentWebhookEvent,
    Product,
    User,
    VendorWallet,
    VendorWalletTransaction,
    VendorWithdrawalRequest,
    Voucher,
)
from app.models.negotiation import NegotiationAgreement, PriceNegotiation
from app.models.payment import PlatformLedgerEntry
from app.schemas.customer_wallet import WalletCheckoutCreate
from app.schemas.negotiation import NegotiationOfferPayload, NegotiationStartPayload
from app.services.loyalty_service import (
    award_order_loyalty_points,
    redeem_points_to_wallet,
    reverse_order_loyalty_points,
)
from app.services.order_expiry_service import lapse_unpaid_order
from tests.conftest import requires_db

pytestmark = requires_db


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    for module in (payments, wallets):
        monkeypatch.setattr(module, "_broadcast_order_realtime", lambda *_a, **_k: None)
        monkeypatch.setattr(module, "_dispatch_vendor_new_order_alerts", lambda *_a, **_k: None)


@pytest.fixture
def shop(db, make_user):
    vendor = make_user(role="vendor")
    store = _store(db, vendor)

    def product(price=690.0, **over):
        row = Product(
            id=f"p-{uuid.uuid4().hex[:10]}", title="Brass lamp", category="Lamps", price=price, stock=20,
            status="active", is_active=True, image_key="lamp", image_url="https://img.test/lamp.jpg",
            store_id=store.id, vendor_user_id=vendor.id, is_negotiable=True, **over,
        )
        db.add(row)
        db.flush()
        return row

    return vendor, product


def _basket(lines, **over):
    subtotal = sum(price * quantity for _, price, quantity in lines)
    return WalletCheckoutCreate(**{
        "source": "buy_now",
        "items": [
            {"product_id": p.id, "title": p.title, "quantity": q, "unit_price": price} for p, price, q in lines
        ],
        "subtotal_amount": subtotal, "shipping_amount": 0, "discount_amount": 0, "total_amount": subtotal,
        "delivery_method": "collect", "address_full_name": "Ama Test", "address_phone": "0244000001",
        "address_street": "1 Test St", "address_city": "Accra", "address_region": "Greater Accra",
        "payment_type": "wallet", "payment_label": "Wallet", **over,
    })


def _agree(db, shopper, vendor, product, price):
    talk = haggling.start_negotiation(db, shopper, NegotiationStartPayload(product_id=product.id, unit_price=price, quantity=1))
    return haggling.accept_offer(db, vendor, talk.id).agreement.id


def _open_checkout(db, shopper, basket):
    order = payments.prepare_order_for_checkout(db, shopper, basket, payment_reference=f"r-{uuid.uuid4().hex}")
    transaction = PaymentTransaction(
        order_id=order.id, user_id=shopper.id, provider="paystack", reference=order.payment_reference,
        currency="GHS", amount_subunit=round(order.total_amount * 100), status="pending",
    )
    db.add(transaction)
    db.commit()
    return order, transaction


def _answer(db, transaction, status, amount=None):
    return payments._reconcile_payment_transaction(
        db, transaction, {"status": status, "amount": amount or transaction.amount_subunit, "currency": "GHS"}
    )


def _wallet(db, user, balance):
    wallet = wallets.get_or_create_customer_wallet(db, user.id)
    wallet.available_balance = balance
    db.commit()
    return wallet


# --- Agreed prices ----------------------------------------------------------


def test_an_agreed_price_given_back_and_used_again_pays_for_one_order(db, make_user, shop):
    vendor, product = shop
    shopper, lamp = make_user(), product()
    agreement = _agree(db, shopper, vendor, lamp, 600.0)
    first, first_payment = _open_checkout(db, shopper, _basket([(lamp, 600.0, 1)]))
    _answer(db, first_payment, "abandoned")
    assert db.get(NegotiationAgreement, agreement).status == "accepted"
    second, second_payment = _open_checkout(db, shopper, _basket([(lamp, 600.0, 1)]))

    _answer(db, second_payment, "success")
    _answer(db, first_payment, "success")

    assert (second.status, second.payment_status) == ("processing", "paid")
    assert first.status == "cancelled"
    assert db.scalar(select(OrderRefund.amount).where(OrderRefund.order_id == first.id)) == 600.0
    db.expire_all()
    assert db.get(NegotiationAgreement, agreement).order_id == str(second.id)


def test_a_late_payment_keeps_its_agreed_price_when_nobody_else_took_it(db, make_user, shop):
    vendor, product = shop
    shopper, lamp = make_user(), product()
    agreement = _agree(db, shopper, vendor, lamp, 600.0)
    order, payment = _open_checkout(db, shopper, _basket([(lamp, 600.0, 1)]))
    _answer(db, payment, "abandoned")
    _answer(db, payment, "success")
    db.expire_all()
    assert order.status == "processing"
    assert db.get(NegotiationAgreement, agreement).status == "used"


def test_an_order_that_lapses_gives_the_agreed_price_back(db, make_user, shop):
    vendor, product = shop
    shopper, lamp = make_user(), product()
    agreement = _agree(db, shopper, vendor, lamp, 600.0)
    order, _ = _open_checkout(db, shopper, _basket([(lamp, 600.0, 1)]))
    assert lapse_unpaid_order(db, order, note="test")
    db.expire_all()
    row = db.get(NegotiationAgreement, agreement)
    assert (row.status, row.order_id) == ("accepted", None)
    assert db.get(PriceNegotiation, row.negotiation_id).status == "agreed"
    assert db.get(Product, lamp.id).stock == 20


def test_two_agreed_prices_fit_in_one_order(db, make_user, shop):
    vendor, product = shop
    shopper, lamp, rug = make_user(), product(), product(price=400.0)
    _agree(db, shopper, vendor, lamp, 600.0)
    _agree(db, shopper, vendor, rug, 300.0)
    order, _ = _open_checkout(db, shopper, _basket([(lamp, 600.0, 1), (rug, 300.0, 1)]))
    assert order.total_amount == 900.0


def test_a_new_offer_can_follow_one_that_was_taken_back(db, make_user, shop):
    _, product = shop
    shopper, lamp = make_user(), product()
    offer = NegotiationStartPayload(product_id=lamp.id, unit_price=500.0, quantity=2)
    talk = haggling.start_negotiation(db, shopper, offer)
    with pytest.raises(HTTPException):
        haggling.start_negotiation(db, shopper, offer)
    haggling.withdraw_offer(db, shopper, talk.id)
    again = haggling.counter_offer(db, shopper, talk.id, NegotiationOfferPayload(unit_price=550.0))
    assert (again.latest_offer.unit_price, again.latest_offer.quantity) == (550.0, 2)
    haggling.withdraw_offer(db, shopper, talk.id)
    assert haggling.start_negotiation(db, shopper, offer).status == "open"


# --- Orders and payments ----------------------------------------------------


@pytest.mark.parametrize("settled", ["paid", "partially_refunded", "refunded"])
def test_checking_an_old_payment_never_reopens_its_order(db, make_user, shop, settled):
    _, product = shop
    order, payment = _open_checkout(db, make_user(), _basket([(product(), 690.0, 1)]))
    _answer(db, payment, "success")
    order.status, order.payment_status = "delivered", settled
    db.commit()
    for status, amount in (("success", None), ("failed", None), ("success", 1)):
        _answer(db, payment, status, amount)
        assert (order.status, order.payment_status) == ("delivered", settled)
    assert payment.status == "paid"


def test_finance_hears_once_about_money_that_does_not_match(db, make_user, shop, monkeypatch):
    _, product = shop
    order, payment = _open_checkout(db, make_user(), _basket([(product(), 690.0, 1)]))
    said = []
    monkeypatch.setattr(payments, "notify_admins_by_sms", lambda _db, **told: said.append(told))
    for _ in range(2):
        _answer(db, payment, "success", 100)
    assert order.payment_status == "failed"
    assert len(said) == 1
    assert order.order_number in said[0]["message"]
    assert "1.00" in said[0]["message"]


def test_the_order_says_what_the_shop_sells(db, make_user, shop):
    _, product = shop
    lamp = product()
    basket = _basket([(lamp, 690.0, 1)])
    basket.items[0].title = "iPhone 17 Pro"
    basket.items[0].image_url = "https://img.test/phone.jpg"
    basket.items[0].unit_price = 689.99
    basket.subtotal_amount = basket.total_amount = 689.99
    order, _ = _open_checkout(db, make_user(), basket)
    line = order.items[0]
    assert (line.title, line.image_url) == ("Brass lamp", lamp.image_url)
    assert (line.unit_price, order.total_amount) == (690.0, 690.0)


def test_a_first_order_voucher_holds_for_one_open_order(db, make_user, shop):
    _, product = shop
    shopper, lamp = make_user(), product()
    db.add(Voucher(code="HELLO50", title="Hello", reward_text="50 off", scope="odos", availability="auto",
                   discount_type="fixed", discount_value=50, first_order_only=True, approval_status="approved"))
    db.flush()
    basket = _basket([(lamp, 690.0, 1)], voucher_code="HELLO50", discount_amount=50, total_amount=640)
    order, _ = _open_checkout(db, shopper, basket)
    with pytest.raises(HTTPException, match="first order"):
        _open_checkout(db, shopper, basket)
    lapse_unpaid_order(db, order, note="test")
    assert _open_checkout(db, shopper, basket)


def test_a_wallet_order_is_booked_like_any_other(db, make_user, shop):
    _, product = shop
    shopper = make_user()
    _wallet(db, shopper, 690.0)
    treasury = get_or_create_platform_treasury_account(db)
    before = (treasury.current_balance, treasury.vendor_liability_balance, treasury.commission_balance)
    placed = wallets.create_wallet_checkout(db, shopper, _basket([(product(), 690.0, 1)]))
    db.refresh(treasury)
    after = (treasury.current_balance, treasury.vendor_liability_balance, treasury.commission_balance)
    assert [round(b - a, 2) for a, b in zip(before, after, strict=True)] == [690.0, 683.1, 6.9]
    assert placed.wallet_balance_after == 0


@pytest.fixture
def ask(db, monkeypatch):
    """Requests as the app sends them, with the name a second try carries."""
    from fastapi.testclient import TestClient
    from test_idempotent_creates import _FakeRedis

    from app.core import idempotency
    from app.core.auth import get_current_user
    from app.core.database import get_db
    from app.main import app

    redis = _FakeRedis()
    monkeypatch.setattr(idempotency, "get_redis", lambda: redis)
    app.dependency_overrides[get_db] = lambda: db

    def send(user, path, body, key):
        app.dependency_overrides[get_current_user] = lambda: user
        return TestClient(app).post(path, json=body, headers={"Idempotency-Key": key})

    yield send
    app.dependency_overrides.clear()


def test_a_wallet_payment_sent_again_is_the_same_order(db, make_user, shop, ask):
    """The phone lost the answer and paid again: one order, and the money goes once."""
    _, product = shop
    shopper = make_user()
    wallet = _wallet(db, shopper, 1000.0)
    lamp = product(price=300.0)
    path = "/api/wallet/customer/checkout"
    basket = _basket([(lamp, 300.0, 1)]).model_dump(mode="json")
    first, again = ask(shopper, path, basket, "w1"), ask(shopper, path, basket, "w1")
    assert (first.status_code, again.status_code) == (200, 200), first.text + again.text
    assert first.json()["order"]["id"] == again.json()["order"]["id"]
    assert again.json()["wallet_balance_after"] == 700

    # A refused payment frees its name, and a new name is a new order.
    dear = _basket([(lamp, 300.0, 3)]).model_dump(mode="json")
    assert ask(shopper, path, dear, "w2").status_code == 400
    assert ask(shopper, path, basket, "w2").json()["order"]["id"] != first.json()["order"]["id"]
    db.refresh(wallet)
    assert wallet.available_balance == 400


def test_a_quote_request_sent_again_is_the_same_request(db, make_user, shop, ask):
    """It used to answer "You already have an open request", so its photos were never sent."""
    from app.models.catalog import Store
    from app.models.service import Service

    vendor, _ = shop
    store = db.scalar(select(Store).where(Store.vendor_user_id == vendor.id))
    store.offerings = ["products", "services"]
    db.add(Service(id="svc_again", slug="svc-again", store_id=store.id, vendor_user_id=vendor.id, title="Wardrobes",
                   status="active", pricing_model="quote", booking_type="quote"))
    db.flush()
    shopper = make_user()
    path, brief = "/api/services/svc_again/quotations", {"brief": "A wardrobe with two doors."}
    first, again = ask(shopper, path, brief, "q1"), ask(shopper, path, brief, "q1")
    assert (first.status_code, again.status_code) == (201, 201), first.text + again.text
    assert first.json()["id"] == again.json()["id"]
    assert ask(shopper, path, brief, "q2").status_code == 400


def test_a_checkout_the_gateway_closed_frees_the_last_one(db, make_user, shop):
    _, product = shop
    shopper, lamp = make_user(), product()
    lamp.stock = 1
    order, payment = _open_checkout(db, shopper, _basket([(lamp, 690.0, 1)]))
    payment.provider, payment.status = "kutanapay", "cancelled"
    db.commit()
    payments._close_ended_checkouts(db, shopper)
    db.expire_all()
    assert order.status == "expired"
    assert db.get(Product, lamp.id).stock == 1


# --- Top-ups ----------------------------------------------------------------


@pytest.fixture
def topup(db, make_user):
    shopper = make_user()
    wallet = _wallet(db, shopper, 0.0)
    row = CustomerWalletTopUp(
        wallet_id=wallet.id, user_id=shopper.id, provider="paystack", reference=f"top-{uuid.uuid4().hex}",
        amount_subunit=10000, currency="GHS", status="pending", provider_transaction_id="chk-1",
    )
    db.add(row)
    db.commit()
    return row, wallet


def test_a_paid_topup_stays_paid(db, topup, monkeypatch):
    row, wallet = topup
    for status in ("success", "failed", "success"):
        monkeypatch.setattr(
            wallets, "verify_transaction",
            lambda _r, status=status: {"data": {"status": status, "amount": 10000, "currency": "GHS"}},
        )
        assert wallets._reconcile_wallet_topup(db, row) == "paid"
    db.refresh(wallet)
    assert wallet.available_balance == 100.0


def test_a_topup_without_an_amount_adds_nothing(db, topup, monkeypatch):
    row, wallet = topup
    row.provider = "kutanapay"
    db.commit()
    monkeypatch.setattr(wallets, "kutanapay_get_checkout", lambda _id: {"status": "paid"})
    monkeypatch.setattr(wallets, "kutanapay_normalize_status", lambda _s: "paid")
    assert wallets._reconcile_wallet_topup(db, row) == "failed"
    db.refresh(wallet)
    assert wallet.available_balance == 0


# --- Webhooks ---------------------------------------------------------------


def test_a_webhook_that_failed_is_tried_again(db, topup, monkeypatch):
    row, wallet = topup
    monkeypatch.setattr(payments, "verify_webhook_signature", lambda *_a: True)
    body = json.dumps({"event": "charge.success", "data": {"id": 7, "reference": row.reference}}).encode()

    def down(_reference):
        raise HTTPException(status_code=502, detail="Paystack is down")

    monkeypatch.setattr(wallets, "verify_transaction", down)
    with pytest.raises(HTTPException):
        payments.handle_paystack_webhook(db, raw_body=body, signature="x")
    monkeypatch.setattr(
        wallets, "verify_transaction",
        lambda _r: {"data": {"status": "success", "amount": 10000, "currency": "GHS"}},
    )
    for _ in range(2):
        assert payments.handle_paystack_webhook(db, raw_body=body, signature="x") == {"received": True}
    db.refresh(wallet)
    assert wallet.available_balance == 100.0
    assert set(db.scalars(
        select(PaymentWebhookEvent.processing_status).where(PaymentWebhookEvent.reference == row.reference)
    )) == {"processed"}


# --- Payouts ----------------------------------------------------------------


@pytest.fixture
def payout(db, make_vendor_wallet):
    wallet = make_vendor_wallet(balance=0.0)
    wallet.pending_withdrawal_balance, wallet.lifetime_earnings = 200.0, 200.0
    request = VendorWithdrawalRequest(
        wallet_id=wallet.id, vendor_user_id=wallet.vendor_user_id, status="processing", amount=200.0,
        payout_method_type="momo", payout_account_name="Test", payout_account_number="0244000001",
        paystack_transfer_reference=f"wd-{uuid.uuid4().hex}",
    )
    db.add(request)
    db.commit()

    def event(kind):
        vendor_wallets.reconcile_paystack_transfer_event(
            db, reference=request.paystack_transfer_reference, event_type=f"transfer.{kind}", transfer_payload={}
        )
        db.commit()
        db.refresh(wallet)
        return (request.status, wallet.available_balance, wallet.pending_withdrawal_balance, wallet.total_withdrawn)

    return event


def test_a_payout_the_bank_sends_back_is_owed_again_once(db, payout):
    held = get_or_create_platform_treasury_account(db).current_balance
    assert payout("success") == ("paid", 0.0, 0.0, 200.0)
    assert payout("failed") == ("paid", 0.0, 0.0, 200.0)
    for kind in ("reversed", "reversed", "failed", "success"):
        assert payout(kind) == ("failed", 200.0, 0.0, 0.0)
    assert get_or_create_platform_treasury_account(db).current_balance == held


def test_a_payout_marked_failed_that_went_out_is_not_owed_twice(db, payout):
    assert payout("failed") == ("failed", 200.0, 0.0, 0.0)
    assert payout("success") == ("paid", 0.0, 0.0, 200.0)
    total = db.scalar(select(func.sum(VendorWalletTransaction.amount)).join(
        VendorWallet, VendorWallet.id == VendorWalletTransaction.wallet_id
    ).where(VendorWallet.pending_withdrawal_balance == 0, VendorWalletTransaction.kind.like("withdrawal_%")))
    assert total == 0


# --- At the same moment -----------------------------------------------------


def _at_once(engine, times, action):
    """Real threads on their own connections: a row lock can't be seen inside one session."""
    from sqlalchemy.orm import Session

    gate, results = threading.Barrier(times), []

    def run():
        with Session(engine, autoflush=False) as session:
            gate.wait(timeout=10)
            try:
                results.append(action(session))
            except HTTPException as error:
                results.append(error.status_code)

    threads = [threading.Thread(target=run) for _ in range(times)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return results


@pytest.fixture
def saved(engine):
    """A session whose rows are really there for other connections, and gone afterwards."""
    from sqlalchemy.orm import Session

    with Session(engine, autoflush=False) as session:
        people = []

        def person(role="customer"):
            user = User(full_name="Race", email=f"race-{uuid.uuid4().hex[:10]}@example.com", role=role)
            session.add(user)
            session.commit()
            people.append(user.id)
            return user

        yield session, person
        session.rollback()
        order_ids = select(Order.id).where(Order.user_id.in_(people)).scalar_subquery()
        session.query(PlatformLedgerEntry).filter(PlatformLedgerEntry.order_id.in_(order_ids)).delete(False)
        session.query(CustomerWalletTransaction).filter(CustomerWalletTransaction.user_id.in_(people)).delete(False)
        session.query(OrderItem).filter(OrderItem.order_id.in_(order_ids)).delete(False)
        session.query(Order).filter(Order.user_id.in_(people)).delete(False)
        session.query(CustomerWallet).filter(CustomerWallet.user_id.in_(people)).delete(False)
        session.query(User).filter(User.id.in_(people)).delete(False)
        session.commit()


def test_the_same_points_are_redeemed_once(engine, saved):
    session, person = saved
    user_id = person().id
    session.add(LoyaltyAccount(user_id=user_id, tier_level="bronze", total_points=500, lifetime_spend=0))
    session.commit()
    answers = _at_once(engine, 5, lambda db: redeem_points_to_wallet(db, user_id, 500)["success"])
    assert sorted(answers) == [False] * 4 + [True]
    assert session.scalar(select(CustomerWallet.available_balance).where(CustomerWallet.user_id == user_id)) == 5.0


def test_the_first_wallet_is_made_once(engine, saved):
    _, person = saved
    user_id = person().id

    def make(db):
        wallet_id = wallets.get_or_create_customer_wallet(db, user_id).id
        db.commit()
        return wallet_id

    assert len(set(_at_once(engine, 5, make))) == 1


def test_a_new_shop_opening_its_earnings_twice_at_once_gets_one_wallet(engine, saved):
    _, person = saved
    vendor_id = person("vendor").id
    assert _at_once(engine, 5, lambda db: vendor_wallets._load_vendor_wallet(db, vendor_id).vendor_user_id) == [vendor_id] * 5


def test_a_voucher_does_not_let_go_of_the_wallet(db, make_user, shop, monkeypatch):
    """Noting the voucher committed, which unlocked a balance that was still being checked."""
    _, product = shop
    shopper, lamp = make_user(), product()
    _wallet(db, shopper, 640.0)
    db.add(Voucher(code="LESS50", title="Less", reward_text="50 off", scope="odos", availability="auto",
                   discount_type="fixed", discount_value=50, approval_status="approved"))
    db.commit()
    basket = _basket([(lamp, 690.0, 1)], voucher_code="LESS50", discount_amount=50, total_amount=640)
    commits = []
    monkeypatch.setattr(db, "commit", lambda: commits.append(True))
    payments.prepare_order_for_checkout(db, shopper, basket, payment_provider="wallet", payment_reference="w")
    assert commits == []


def test_a_topup_already_in_the_wallet_is_only_marked_paid(db, topup, monkeypatch):
    row, wallet = topup
    monkeypatch.setattr(
        wallets, "verify_transaction",
        lambda _r: {"data": {"status": "success", "amount": 10000, "currency": "GHS"}},
    )
    wallets._reconcile_wallet_topup(db, row)
    row.status = "pending"
    db.commit()
    assert wallets._reconcile_wallet_topup(db, row) == "paid"
    db.refresh(wallet)
    assert wallet.available_balance == 100.0


def test_cancelling_the_rest_refunds_only_the_rest(db, make_user):
    from app.models.order import OrderPackage
    from app.services.refund_service import quote_refund

    first, second = make_user(role="vendor"), make_user(role="vendor")
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8]}", user_id=make_user().id, subtotal_amount=300, shipping_amount=34,
        total_amount=334, address_full_name="T", address_phone="0244000001", address_street="1", address_city="Accra",
        address_region="Greater Accra", payment_type="wallet", payment_label="Wallet", payment_status="paid",
    )
    for vendor, price, fee, number in ((first, 100, 15, 1), (second, 200, 19, 2)):
        order.items.append(OrderItem(
            product_id="p", title="P", quantity=1, unit_price=price, line_total=price, vendor_user_id=vendor.id,
        ))
        order.packages.append(OrderPackage(vendor_user_id=vendor.id, package_number=number, delivery_fee=fee))
    db.add(order)
    db.flush()
    db.add(OrderRefund(reference=f"R-{uuid.uuid4().hex[:8]}", order_id=order.id, vendor_user_id=first.id, amount=115,
                       items_amount=100, delivery_amount=15, status="successful"))
    db.flush()
    quote = quote_refund(db, order)
    assert (quote.items_amount, quote.delivery_amount, quote.amount) == (200, 19, 219)


def test_a_first_loyalty_account_does_not_end_the_delivery_half_way(db, make_user, monkeypatch):
    from app.services.loyalty_service import get_or_create_loyalty_account

    monkeypatch.setattr(db, "commit", lambda: pytest.fail("committed"))
    assert get_or_create_loyalty_account(db, make_user()).total_points == 0


def test_an_order_is_finished_when_its_last_open_part_is_cancelled(db, make_user):
    from app.controllers.order_cancellation_controller import VENDOR_REASONS, cancel_vendor_package
    from app.models import LoyaltyTransaction
    from app.models.order import OrderPackage

    shopper, first, second = make_user(), make_user(role="vendor"), make_user(role="vendor")
    order = Order(
        order_number=f"ORD-{uuid.uuid4().hex[:8]}", user_id=shopper.id, subtotal_amount=300, shipping_amount=0,
        total_amount=300, address_full_name="T", address_phone="0244000001", address_street="1", address_city="Accra",
        address_region="Greater Accra", payment_type="momo", payment_label="MTN", payment_status="paid",
        status="processing",
    )
    for vendor, price, number, stage, delivery in (
        (first, 100, 1, "delivered", "delivered"), (second, 200, 2, "pending", "not_dispatched"),
    ):
        order.items.append(OrderItem(
            product_id="p", title="P", quantity=1, unit_price=price, line_total=price, vendor_user_id=vendor.id,
        ))
        order.packages.append(OrderPackage(
            vendor_user_id=vendor.id, package_number=number, items_subtotal=price, vendor_status=stage,
            delivery_status=delivery, delivered_at=datetime.now(UTC) - timedelta(days=1) if number == 1 else None,
        ))
    db.add(order)
    db.commit()
    cancel_vendor_package(db, second, str(order.id), second.id, reason_code=sorted(VENDOR_REASONS)[0])
    assert order.status == "delivered"
    assert order.delivered_at is not None
    earned = db.scalar(select(LoyaltyTransaction.points_amount).where(LoyaltyTransaction.order_id == order.id))
    assert earned == 100


def test_points_cashed_in_before_a_return_come_back_out_of_the_refund(db, make_user, shop):
    shopper = make_user()
    _, product = shop
    wallet = _wallet(db, shopper, 0)
    order, _ = _open_checkout(db, shopper, _basket([(product(price=840.0), 840.0, 1)]))
    order.packages.clear()
    award_order_loyalty_points(db, order)
    assert redeem_points_to_wallet(db, shopper.id, 800)["success"]
    wallet.available_balance += 840

    reverse_order_loyalty_points(db, order, 840.0)
    db.flush()

    account = db.scalar(select(LoyaltyAccount).where(LoyaltyAccount.user_id == shopper.id))
    assert (wallet.available_balance, account.total_points) == (840, 0)
    assert db.scalar(
        select(CustomerWalletTransaction.amount).where(CustomerWalletTransaction.kind == "debit_loyalty_reversal")
    ) == -8
