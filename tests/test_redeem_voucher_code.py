"""Any live code a shopper was given can be saved by typing it."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from test_provider_projects import _store

from app.controllers.voucher_controller import list_user_vouchers, redeem_voucher_code
from app.models import Voucher


@pytest.fixture
def shop_voucher(db, make_user):
    store = _store(db, make_user(role="vendor"))

    def make(**over):
        voucher = Voucher(**{
            "code": "ADOM10", "title": "Ten off", "reward_text": "10% off", "scope": "store", "store_id": store.id,
            "discount_type": "percent", "discount_value": 10, "availability": "claim",
            "is_active": True, "approval_status": "approved", **over,
        })
        db.add(voucher)
        db.flush()
        return voucher

    return make


def test_a_shops_own_code_is_saved_once(db, make_user, shop_voucher):
    voucher, shopper = shop_voucher(), make_user()
    for typed in (" adom10 ", "ADOM10"):
        assert redeem_voucher_code(db, shopper, typed).code == "ADOM10"
    assert [v.id for v in list_user_vouchers(db, shopper)].count(voucher.id) == 1


@pytest.mark.parametrize(
    "over", [{"approval_status": "pending"}, {"is_active": False}, {"availability": "assigned"}]
)
def test_other_codes_all_get_the_same_answer(db, make_user, shop_voucher, over):
    shop_voucher(**over)
    shopper = make_user()
    answers = set()
    for typed in ("ADOM10", "NO-SUCH-CODE"):
        with pytest.raises(HTTPException) as refused:
            redeem_voucher_code(db, shopper, typed)
        answers.add((refused.value.status_code, refused.value.detail))
    assert len(answers) == 1
