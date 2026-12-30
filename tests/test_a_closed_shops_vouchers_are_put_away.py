"""A suspended shop's vouchers are neither listed, saved nor taken off a price, and come back with the shop."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from test_provider_projects import _store

from app.controllers.voucher_controller import claim_voucher, list_store_vouchers, list_user_vouchers, redeem_voucher_code
from app.models import Voucher
from app.services.promotion_service import validate_voucher_for_checkout


@pytest.fixture
def shop(db, make_user):
    store = _store(db, make_user(role="vendor"))
    voucher = Voucher(
        code="ADOM10", title="Ten off", reward_text="10% off", scope="store", store_id=store.id, discount_type="percent",
        discount_value=10, availability="claim", is_active=True, approval_status="approved",
    )
    db.add(voucher)
    db.flush()
    return store, voucher


def _refused(call) -> int:
    with pytest.raises(HTTPException) as refused:
        call()
    return refused.value.status_code


def test_suspended_then_restored(db, make_user, shop):
    store, voucher = shop
    saved_before, newcomer = make_user(), make_user()
    claim_voucher(db, saved_before, str(voucher.id))
    assert [v.id for v in list_store_vouchers(db, store.id)] == [voucher.id]

    store.status = "suspended"
    db.flush()
    assert _refused(lambda: list_store_vouchers(db, store.id)) == 404
    assert _refused(lambda: claim_voucher(db, newcomer, str(voucher.id))) == 400
    assert _refused(lambda: redeem_voucher_code(db, newcomer, "ADOM10")) == 404
    assert voucher.id not in [v.id for v in list_user_vouchers(db, saved_before)]
    basket = [SimpleNamespace(product_id="p", quantity=1, unit_price=50.0)]
    assert _refused(lambda: validate_voucher_for_checkout(db, saved_before, voucher, basket, 0)) == 400

    store.status = "active"
    db.flush()
    assert voucher.id in [v.id for v in list_user_vouchers(db, saved_before)]
    assert redeem_voucher_code(db, newcomer, "ADOM10").code == "ADOM10"
