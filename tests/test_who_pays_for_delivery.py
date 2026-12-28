"""Money rules for ODOS deliveries: a package ODOS loses, a delivery the shop
gives away, and what a suspended rider has already earned. And the history that
tells a rider how each trip came to them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import (
    CourierWithdrawalRequest,
    Delivery,
    DeliveryEvent,
    DeliveryOffer,
    PlatformLedgerEntry,
    VendorWallet,
    VendorWalletTransaction,
)
from tests.conftest import requires_db
from tests.test_delivery_abuse import MANAGER
from tests.test_delivery_live import _wallet, live  # noqa: F401  (fixtures)
from tests.test_delivery_stage1 import (  # noqa: F401  (fixtures)
    clean_zones,
    client_as,
    dispatch_on,
    make_paid_order,
    make_rider,
    make_vendor,
    rbac_admin,
)
from tests.test_delivery_stage2 import _verify_dropoff, _verify_pickup, run  # noqa: F401  (fixtures)

pytestmark = requires_db


def _shop_wallet(db, r):
    return db.scalar(select(VendorWallet).where(VendorWallet.vendor_user_id == r.vendor_user.id))


def _booked(db, r, kind):
    return [
        e.amount for e in db.scalars(
            select(PlatformLedgerEntry).where(
                PlatformLedgerEntry.order_id == r.order.id, PlatformLedgerEntry.kind == kind
            )
        )
    ]


def _net(r):
    from app.services.finance_math import vendor_allocation_map

    return vendor_allocation_map(r.order)[r.vendor_user.id]["net_amount"]


# --- A lost package ------------------------------------------------------------


def _lose(client_as, rbac_admin, r, **body):
    return client_as(rbac_admin(MANAGER)).post(
        f"/api/admin/delivery/deliveries/{r.delivery.id}/report-lost", json={"reason": "Phone off", **body}
    )


def test_odos_repays_the_shop_for_a_package_its_rider_lost(db, live, client_as, rbac_admin):
    _verify_pickup(db, live)
    assert _lose(client_as, rbac_admin, live).status_code == 200
    wallet = _shop_wallet(db, live)
    assert wallet.available_balance == _net(live) > 0
    assert _booked(db, live, "lost_package_compensation") == [_net(live)]
    assert _wallet(db, live.courier) == 0
    from app.services.financial_integrity_service import check_vendor_wallet_balances

    assert not [d for d in check_vendor_wallet_balances(db) if d.subject_id == str(live.vendor_user.id)]
    # Once: the delivery can't be lost again, and the credit has its own key.
    assert _lose(client_as, rbac_admin, live).status_code == 409
    from app.controllers.wallet_controller import compensate_lost_package

    assert compensate_lost_package(db, live.order, live.package, live.delivery.id) == 0
    assert _shop_wallet(db, live).available_balance == _net(live)


def test_a_loss_that_looks_arranged_pays_nobody_yet(db, live, client_as, rbac_admin):
    _verify_pickup(db, live)
    assert _lose(client_as, rbac_admin, live, pay_shop=False).status_code == 200
    assert _shop_wallet(db, live) is None


def test_a_shop_whose_own_rider_lost_it_is_not_repaid(db, run, client_as, rbac_admin):
    r = run(vendor_rider=True)
    _verify_pickup(db, r)
    assert _lose(client_as, rbac_admin, r).status_code == 200
    assert _shop_wallet(db, r) is None


# --- Free delivery ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("shop", "subtotal", "fee", "share"),
    [
        ({}, 50, 20, 0),                                   # ODOS's own terms
        ({}, 400, 0, 0),                                   # ODOS's own free delivery: ODOS pays
        ({"free_delivery_threshold": 0}, 50, 0, 20),       # the shop always delivers free
        ({"free_delivery_threshold": 40}, 50, 0, 20),      # free from the shop's own amount
        ({"delivery_fee_economy": 5}, 50, 5, 15),          # cheaper than ODOS charges
        ({"delivery_fee_economy": 5}, 400, 0, 0),          # ODOS would have given this one away
        ({"delivery_fee_economy": 30}, 50, 30, 0),         # dearer
    ],
)
def test_whoever_gives_the_delivery_away_pays_for_it(shop, subtotal, fee, share):
    from app.models import Store
    from app.services.delivery_service import DeliveryConfig
    from app.services.package_pricing_service import PackageGroup, quote_package

    config = DeliveryConfig(economy_fee=20, free_shipping_threshold=299)
    store = Store(id="s", title="S", **shop)
    quote = quote_package(PackageGroup(None, "s", "S", store, subtotal), "economy", config)
    assert (quote.delivery_fee, quote.shop_delivery_share) == (fee, share)


@pytest.mark.parametrize("share", [20, 5000])
def test_the_shop_pays_its_share_when_an_odos_rider_carried_it(db, run, share):
    from app.controllers.wallet_controller import settle_vendor_wallets_for_order

    r = run(fee=0)
    r.package.shop_delivery_share = share
    _verify_pickup(db, r)
    _verify_dropoff(db, r)
    settle_vendor_wallets_for_order(db, r.order, vendor_scope={r.vendor_user.id})
    db.flush()
    # Never more than the sale made.
    paid = min(share, _net(r))
    sale = db.scalar(
        select(VendorWalletTransaction).where(
            VendorWalletTransaction.order_id == r.order.id, VendorWalletTransaction.kind == "sale_settlement"
        )
    )
    assert sale.amount == pytest.approx(_net(r) - paid)
    assert sale.delivery_fee_amount == -paid
    assert _booked(db, r, "odos_delivery_income") == [paid]


def test_a_shop_using_its_own_rider_pays_nothing_extra(db, run):
    from app.controllers.wallet_controller import settle_vendor_wallets_for_order

    r = run(vendor_rider=True, fee=0)
    r.package.shop_delivery_share = 20
    _verify_pickup(db, r)
    _verify_dropoff(db, r)
    settle_vendor_wallets_for_order(db, r.order, vendor_scope={r.vendor_user.id})
    assert _shop_wallet(db, r).available_balance == _net(r)
    assert _booked(db, r, "odos_delivery_income") == []


# --- A suspended rider's money ----------------------------------------------------


def test_a_suspended_riders_payout_waits_for_a_written_reason(db, live, rbac_admin):
    from fastapi import HTTPException

    from app.services.courier_wallet_service import admin_approve, admin_mark_paid
    from app.services.delivery_settlement_service import lock_courier_wallet

    wallet = lock_courier_wallet(db, live.courier.id)
    wallet.lifetime_earnings = wallet.pending_withdrawal_balance = 40
    request = CourierWithdrawalRequest(
        wallet_id=wallet.id, courier_id=live.courier.id, amount=40, status="pending",
        payout_method_type="mobile_money", payout_account_name="K", payout_account_number="0240000000",
    )
    db.add(request)
    live.courier.status = "suspended"
    db.flush()
    admin = rbac_admin({"payouts.approve", "payouts.process"})
    for attempt in (
        lambda: admin_mark_paid(db, admin, request.id, "REF1"),
        lambda: admin_approve(db, admin, request.id),
        lambda: admin_approve(db, admin, request.id, "  "),
    ):
        with pytest.raises(HTTPException) as refused:
            attempt()
        assert refused.value.status_code == 409
    admin_approve(db, admin, request.id, "Checked: nothing owed to ODOS")
    admin_mark_paid(db, admin, request.id, "REF1")
    db.refresh(wallet)
    assert request.status == "paid" and wallet.total_withdrawn == 40


# --- History ------------------------------------------------------------------------


def _came_by(client_as, r):
    body = client_as(r.rider_user).get(f"/api/courier/deliveries/{r.delivery.id}").json()["delivery"]
    return body["came_by"]


def test_history_says_how_each_trip_came(db, live, client_as):
    assert _came_by(client_as, live) == "offer"
    offer = db.scalar(select(DeliveryOffer).where(DeliveryOffer.status == "claimed",
                                                  DeliveryOffer.delivery_id == live.delivery.id))
    offer.requested_by, offer.invited_courier_ids = "shop", [str(live.courier.id)]
    db.flush()
    assert _came_by(client_as, live) == "asked"
    # The one the shop asked let it pass, and it went round to others.
    offer.invited_courier_ids = ["someone-else", str(live.courier.id)]
    db.flush()
    assert _came_by(client_as, live) == "offer"
    for minutes, actor, said in ((1, "vendor", "shop"), (2, "admin", "odos")):
        db.add(DeliveryEvent(
            delivery_id=live.delivery.id, event="assign", actor_type=actor,
            occurred_at=datetime.now(UTC) + timedelta(minutes=minutes),
        ))
        db.flush()
        assert _came_by(client_as, live) == said


def test_history_goes_all_the_way_back_and_can_be_searched(db, live, client_as, make_paid_order, make_rider):
    done = datetime.now(UTC) - timedelta(days=30)
    made = []
    for i in range(5):
        order = make_paid_order(live.vendor_user, live.store)
        made.append(Delivery(
            order_id=order.id, courier_id=live.courier.id, vendor_id=live.store.id, fleet="odos",
            pickup_name="100% Kente" if i == 0 else "Osu Fabrics", dropoff_area="Labone",
            status="returned" if i == 1 else "delivered",
            # Two at the very same moment: neither may be skipped between pages.
            delivered_at=None if i == 1 else done + timedelta(days=min(i, 3)),
            returned_at=done + timedelta(days=1) if i == 1 else None,
        ))
    db.add_all(made)
    db.flush()
    rider = client_as(live.rider_user)
    seen, after = [], None
    while True:
        page = rider.get("/api/courier/deliveries/history", params={"limit": 2, **({"after": after} if after else {})})
        assert page.status_code == 200, page.text
        if not page.json():
            break
        seen += [d["id"] for d in page.json()]
        after = seen[-1]
    assert sorted(seen) == sorted(str(d.id) for d in made) and seen[-1] == str(made[0].id)

    def found(**params):
        rows = rider.get("/api/courier/deliveries/history", params=params).json()
        return {d["id"] for d in rows}

    assert found(search="kente labone") == {str(made[0].id)}
    assert found(search="100%") == {str(made[0].id)}  # a sign to type, not a wildcard
    assert found(search=f"#{made[2].order.order_number}") == {str(made[2].id)}
    assert found(outcome="not_delivered") == {str(made[1].id)}
    assert found(since=(done + timedelta(days=2, hours=1)).isoformat()) == {str(made[3].id), str(made[4].id)}
    # Someone else's delivery is no way into their list.
    stranger, _ = make_rider()
    assert client_as(stranger).get(
        "/api/courier/deliveries/history", params={"after": str(made[0].id)}
    ).status_code == 404
