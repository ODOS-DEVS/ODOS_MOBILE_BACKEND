"""A promotion costs what it says, from when it starts until it ends."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from test_provider_projects import _store

from app.controllers.admin.promotions import _replace_flash_sale_event_products
from app.controllers.campaign_controller import (
    review_admin_campaign_opt_in,
    submit_vendor_campaign_products,
)
from app.controllers.deals_controller import get_deals_hub
from app.controllers.flash_sale_nominations_controller import (
    create_vendor_flash_sale_nomination,
    list_vendor_flash_sale_nominations,
    review_admin_flash_sale_nomination,
)
from app.controllers.vendor.campaigns import (
    archive_vendor_voucher,
    list_vendor_voucher_redemptions,
    list_vendor_vouchers,
)
from app.controllers.voucher_controller import list_user_vouchers
from app.models import Product, VendorStatus, Voucher
from app.models.catalog import (
    FlashSaleEvent,
    FlashSaleEventProduct,
    MerchandisingCampaign,
    MerchandisingCampaignOptIn,
)
from app.models.negotiation import NegotiationAgreement, PriceNegotiation
from app.schemas.admin import AdminFlashSaleNominationReview, AdminMerchandisingCampaignUpsert, AdminVoucherUpsert
from app.schemas.catalog import VendorCampaignSubmissionItem
from app.schemas.order import OrderItemCreate
from app.schemas.vendor import VendorFlashSaleNominationCreate
from app.services.campaign_service import resolve_campaign_products
from app.services.negotiation_service import validate_offer
from app.services.pricing_service import resolve_cart_line_prices, seconds_until_prices_change
from app.services.promotion_engine import calculate_best_discount, calculate_voucher_quote
from app.services.promotion_service import validate_voucher_configuration


@pytest.fixture
def shop(db, make_user, monkeypatch):
    monkeypatch.setattr(
        "app.controllers.flash_sale_nominations_controller._dispatch_admin_flash_sale_nomination_alert",
        lambda *a, **k: None,
    )
    vendor = make_user(role="vendor")
    vendor.vendor_status = VendorStatus.APPROVED
    store = _store(db, vendor)
    store.status = "active"
    store.verification_status = "verified"

    def product(price=200, **over):
        row = Product(**{
            "id": f"p-{uuid.uuid4().hex[:10]}", "title": "Shirt", "category": "Clothes", "price": price,
            "stock": 50, "status": "active", "is_active": True, "image_key": "k.jpg",
            "store_id": store.id, "vendor_user_id": vendor.id, **over,
        })
        db.add(row)
        db.flush()
        return row

    def sale(starts=-1, ends=5, **prices):
        now = datetime.now(UTC)
        event = FlashSaleEvent(
            slug=f"sale-{uuid.uuid4().hex[:8]}", title="Weekend", is_active=True,
            starts_at=now + timedelta(hours=starts), ends_at=now + timedelta(hours=ends),
        )
        db.add(event)
        db.flush()
        return event

    def put_in(event, row, price, **over):
        entry = FlashSaleEventProduct(event_id=event.id, product_id=row.id, flash_sale_price=price, **over)
        db.add(entry)
        db.flush()
        return entry

    def price(row, user=None, unit_price=1):
        line = OrderItemCreate(product_id=row.id, title=row.title, quantity=1, unit_price=unit_price)
        (found,) = resolve_cart_line_prices(db, [line], user_id=user.id if user else None).values()
        return found

    shop = type("Shop", (), {})()
    shop.vendor, shop.store = vendor, store
    shop.product, shop.sale, shop.put_in, shop.price = product, sale, put_in, price
    return shop


def test_a_sale_changes_nothing_before_it_starts(shop):
    row = shop.product()
    shop.put_in(shop.sale(starts=24, ends=48), row, 120)
    assert shop.price(row).sale_price == 200
    assert not shop.price(row).is_flash_sale


def test_the_better_of_two_sales_wins_and_an_unpriced_one_does_not_hide_it(shop):
    row = shop.product()
    shop.put_in(shop.sale(ends=1), row, None)
    shop.put_in(shop.sale(ends=2), row, 150)
    shop.put_in(shop.sale(ends=9), row, 120, max_per_user=2)
    assert shop.price(row).sale_price == 120
    assert shop.price(row).flash_max_per_user == 2


def test_a_cheaper_campaign_is_not_held_to_the_flash_limits(db, shop):
    row = shop.product()
    shop.put_in(shop.sale(), row, 150, stock_limit=1)
    campaign = MerchandisingCampaign(
        slug=f"c-{uuid.uuid4().hex[:8]}", title="Week", status="active", is_active=True, visibility="public",
    )
    db.add(campaign)
    db.flush()
    db.add(MerchandisingCampaignOptIn(
        campaign_id=campaign.id, product_id=row.id, vendor_user_id=shop.vendor.id, status="approved",
        proposed_price=100, proposed_old_price=200,
    ))
    db.flush()
    found = shop.price(row)
    assert found.sale_price == 100 and found.is_on_sale
    assert not found.is_flash_sale and found.flash_event_id is None and found.flash_stock_limit is None


def test_editing_a_sale_keeps_its_prices(db, shop):
    event = shop.sale()
    kept, dropped, added = shop.product(), shop.product(), shop.product()
    entry = shop.put_in(event, kept, 120, stock_limit=9, units_sold=4, max_per_user=2)
    shop.put_in(event, dropped, 130)
    _replace_flash_sale_event_products(db, event, [added.id, kept.id])
    db.flush()
    rows = {
        r.product_id: r
        for r in db.scalars(select(FlashSaleEventProduct).where(FlashSaleEventProduct.event_id == event.id))
    }
    assert set(rows) == {kept.id, added.id}
    assert (entry.flash_sale_price, entry.stock_limit, entry.units_sold, entry.max_per_user) == (120, 9, 4, 2)
    assert (rows[added.id].sort_order, entry.sort_order) == (1, 2)


def test_a_price_is_not_kept_past_the_end_of_its_sale(db, shop):
    shop.sale(ends=20 / 3600)
    assert 0 < seconds_until_prices_change(db, 60) <= 20
    assert seconds_until_prices_change(db, 5) == 5


def test_nominations(db, shop, make_user):
    admin = make_user(role="admin")
    event, row = shop.sale(), shop.product()

    def nominate(to, price=150):
        return create_vendor_flash_sale_nomination(
            db, shop.vendor,
            VendorFlashSaleNominationCreate(product_id=row.id, event_id=to.id, proposed_price=price),
        )

    def review(nomination, **over):
        return review_admin_flash_sale_nomination(
            db, admin, str(nomination.id), AdminFlashSaleNominationReview(**over)
        )

    with pytest.raises(HTTPException) as ended:
        nominate(shop.sale(starts=-5, ends=-1))
    assert "ended" in ended.value.detail

    first = nominate(event)
    with pytest.raises(HTTPException) as twice:
        nominate(event)
    assert twice.value.status_code == 409

    with pytest.raises(HTTPException) as dear:
        review(first, status="approved", flash_sale_price=250)
    assert "GH₵200.00" in dear.value.detail

    review(first, status="approved")
    assert shop.price(row).sale_price == 150
    review(first, status="rejected")
    assert shop.price(row).sale_price == 200


def test_an_offer_must_beat_todays_price(shop):
    row = shop.product()
    validate_offer(row, unit_price=140, quantity=1, todays_price=150)
    with pytest.raises(HTTPException) as refused:
        validate_offer(row, unit_price=160, quantity=1, todays_price=150)
    assert "today's price of GH₵150.00" in refused.value.detail


def test_a_sale_below_the_agreed_price_can_be_taken(db, shop, make_user):
    shopper, row, now = make_user(), shop.product(), datetime.now(UTC)
    talk = PriceNegotiation(
        reference=f"NEG-{uuid.uuid4().hex[:6]}", product_id=row.id, store_id=shop.store.id,
        customer_user_id=shopper.id, vendor_user_id=shop.vendor.id, listed_unit_price=200, status="agreed",
    )
    db.add(talk)
    db.flush()
    db.add(NegotiationAgreement(
        reference=f"AGR-{uuid.uuid4().hex[:6]}", negotiation_id=talk.id, product_id=row.id,
        vendor_user_id=shop.vendor.id, customer_user_id=shopper.id, listed_unit_price=200, agreed_unit_price=160,
        quantity=1, status="accepted", accepted_at=now, expires_at=now + timedelta(days=1),
    ))
    db.flush()
    assert shop.price(row, shopper, 160).is_negotiated_price
    shop.put_in(shop.sale(), row, 120)
    assert shop.price(row, shopper, 160).sale_price == 160
    cheaper = shop.price(row, shopper, 120)
    assert cheaper.sale_price == 120 and cheaper.is_flash_sale and not cheaper.is_negotiated_price


def test_deals_are_what_is_reduced_now_in_open_shops(db, shop):
    reduced, flash, plain, soon = shop.product(old_price=1000), shop.product(), shop.product(), shop.product()
    shop.put_in(shop.sale(), flash, 20)
    shop.put_in(shop.sale(starts=5, ends=9), soon, 20)

    def deals():
        ours = {reduced.id, flash.id, plain.id, soon.id}
        return {p.id for p in get_deals_hub(db).deal_products} & ours

    assert deals() == {reduced.id, flash.id}
    shop.store.status = "suspended"
    db.flush()
    assert deals() == set()


def test_times_without_a_zone_are_utc():
    mixed = {"starts_at": "2027-01-01T00:00:00", "ends_at": "2027-01-02T00:00:00Z"}
    for made in (
        AdminVoucherUpsert(code="AB", title="Ab", discount_type="percent", discount_value=5, **mixed),
        AdminMerchandisingCampaignUpsert(slug="ab", title="Ab", **mixed),
    ):
        assert made.ends_at - made.starts_at == timedelta(days=1)


@pytest.mark.parametrize(
    ("kind", "value", "owner"), [("percent", 0, "vendor"), ("fixed", 0, "platform"), ("bogo", 1, "vendor")]
)
def test_a_voucher_that_takes_nothing_off_is_refused(kind, value, owner):
    with pytest.raises(HTTPException) as refused:
        validate_voucher_configuration(
            scope="store", availability="auto", discount_type=kind, discount_value=value, starts_at=None,
            ends_at=None, usage_limit=None, per_user_limit=None, store_id="s", owner_type=owner,
        )
    assert refused.value.status_code == 400


def test_a_voucher_that_has_not_started_is_not_called_expired(db, make_user):
    code = f"SOON{uuid.uuid4().hex[:6].upper()}"
    db.add(Voucher(
        code=code, title="Soon", reward_text="10% off", scope="odos", discount_type="percent", discount_value=10,
        availability="auto", is_active=True, starts_at=datetime.now(UTC) + timedelta(days=1),
    ))
    db.flush()
    assert code not in [v.code for v in list_user_vouchers(db, make_user())]


@pytest.fixture
def basket(db, shop, make_user):
    def voucher(percent, **over):
        row = Voucher(**{
            "code": f"V{uuid.uuid4().hex[:7].upper()}", "title": "Off", "reward_text": "Off", "scope": "odos",
            "discount_type": "percent", "discount_value": percent, "availability": "auto", "is_active": True, **over,
        })
        db.add(row)
        db.flush()
        return row

    for other in db.scalars(select(Voucher).where(Voucher.auto_apply.is_(True))):
        other.is_active = False
    line = OrderItemCreate(product_id=shop.product().id, title="Shirt", quantity=1, unit_price=200)
    shopper = make_user()

    def price(code=None):
        return calculate_best_discount(db, shopper, [line], 0, voucher_code=code)

    return voucher, price


def test_a_typed_code_is_never_worth_less_than_it_says(basket):
    voucher, price = basket
    voucher(5, auto_apply=True, priority=9)
    typed = voucher(10)
    assert price().discount_amount == 10
    assert price(typed.code).discount_amount == 20


def test_a_member_discount_can_be_priced_when_it_is_switched_on(db, shop, make_user, monkeypatch):
    from app.controllers.voucher_controller import calculate_promotions
    from app.core.config import settings
    from app.schemas.voucher import PromotionCalculateRequest
    from app.services.loyalty_service import get_or_create_loyalty_account

    monkeypatch.setattr(settings, "loyalty_tier_discounts_enabled", True)
    shopper = make_user()
    get_or_create_loyalty_account(db, shopper).tier_level = "silver"
    line = OrderItemCreate(product_id=shop.product().id, title="Shirt", quantity=1, unit_price=200)
    answer = calculate_promotions(db, shopper, PromotionCalculateRequest(items=[line], shipping_amount=0))
    tier = next(promo for promo in answer.applied_promotions if promo.promotion_type == "loyalty_tier")
    assert tier.voucher_id is None and tier.discount_amount == 10


def test_codes_that_add_up_still_do(basket):
    voucher, price = basket
    voucher(5, auto_apply=True, stackable=True, priority=9)
    typed = voucher(10, stackable=True)
    assert price(typed.code).discount_amount == 30


def test_turning_down_a_campaign_entry_takes_it_out(db, shop, make_user):
    admin, row = make_user(role="admin"), shop.product()
    campaign = MerchandisingCampaign(
        slug=f"c-{uuid.uuid4().hex[:8]}", title="Week", status="active", is_active=True, visibility="public",
        allow_vendor_opt_in=True,
    )
    db.add(campaign)
    db.flush()
    enter = [VendorCampaignSubmissionItem(product_id=row.id, proposed_price=150)]
    shop.store.verification_status = "unverified"
    with pytest.raises(HTTPException) as unverified:
        submit_vendor_campaign_products(db, shop.vendor, campaign.slug, enter)
    assert unverified.value.status_code == 403
    shop.store.verification_status = "verified"
    assert submit_vendor_campaign_products(db, shop.vendor, campaign.slug, enter).submitted == 1
    entry = db.scalar(select(MerchandisingCampaignOptIn).where(MerchandisingCampaignOptIn.campaign_id == campaign.id))

    def listed():
        return [p.id for p in resolve_campaign_products(db, campaign, limit=10, offset=0)[0]]

    review_admin_campaign_opt_in(db, admin, entry.id, status_value="approved")
    assert listed() == [row.id] and shop.price(row).sale_price == 150
    review_admin_campaign_opt_in(db, admin, entry.id, status_value="rejected")
    assert listed() == [] and shop.price(row).sale_price == 200


def test_a_changed_sale_clears_every_page_that_shows_its_price(monkeypatch):
    from app.core import cache

    cleared = []
    monkeypatch.setattr(cache, "cache_delete_matching", cleared.append)
    monkeypatch.setattr(cache, "cache_delete", lambda *keys: None)
    cache.invalidate_catalog_flash_sale_events()
    assert {"catalog:product*", "catalog:deal-products*"} <= set(cleared)


def test_a_voucher_for_chosen_products_says_so(db, shop, make_user):
    row, other, shopper = shop.product(), shop.product(), make_user()
    voucher = Voucher(
        code=f"SOME{uuid.uuid4().hex[:6].upper()}", title="Some", reward_text="10% off", scope="store",
        store_id=shop.store.id, owner_type="vendor", discount_type="percent", discount_value=10, max_discount=30,
        availability="auto", is_active=True, product_ids=[other.id],
    )
    db.add(voucher)
    db.flush()
    line = OrderItemCreate(product_id=row.id, title="Shirt", quantity=1, unit_price=200)
    with pytest.raises(HTTPException) as refused:
        calculate_voucher_quote(db, shopper, voucher.code, [line], 0)
    assert "only applies to chosen products from" in refused.value.detail
    (saved,) = [v for v in list_user_vouchers(db, shopper) if v.code == voucher.code]
    assert saved.chosen_products_only and saved.max_discount == 30


def test_an_archived_voucher_leaves_the_shops_list(db, shop):
    voucher = Voucher(
        code=f"OLD{uuid.uuid4().hex[:6].upper()}", title="Old", reward_text="10% off", scope="store",
        store_id=shop.store.id, owner_type="vendor", discount_type="percent", discount_value=10,
        availability="auto", is_active=True,
    )
    db.add(voucher)
    db.flush()
    assert [v.code for v in list_vendor_vouchers(db, shop.vendor)] == [voucher.code]
    archive_vendor_voucher(db, shop.vendor, voucher.id)
    assert list_vendor_vouchers(db, shop.vendor) == [] and not voucher.is_active
    with pytest.raises(HTTPException) as gone:
        list_vendor_voucher_redemptions(db, shop.vendor, voucher.id)
    assert gone.value.status_code == 404


def test_an_entry_says_when_its_sale_is_over(db, shop):
    event = shop.sale()
    create_vendor_flash_sale_nomination(
        db, shop.vendor, VendorFlashSaleNominationCreate(product_id=shop.product().id, event_id=event.id, proposed_price=150)
    )
    assert [e.event_ended for e in list_vendor_flash_sale_nominations(db, shop.vendor)] == [False]
    event.ends_at = datetime.now(UTC) - timedelta(minutes=1)
    db.flush()
    assert [e.event_ended for e in list_vendor_flash_sale_nominations(db, shop.vendor)] == [True]
