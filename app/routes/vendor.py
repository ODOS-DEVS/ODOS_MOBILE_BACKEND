import json
import math
import uuid
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.controllers.campaign_controller import (
    create_vendor_campaign_opt_in,
    get_vendor_campaign_brief,
    list_vendor_campaign_opt_ins,
    list_vendor_open_campaigns,
    submit_vendor_campaign_products,
)
from app.controllers.flash_sale_nominations_controller import (
    create_vendor_flash_sale_nomination,
    list_vendor_flash_sale_nominations,
)
from app.controllers.order_cancellation_controller import cancel_vendor_package
from app.controllers.store_section_controller import (
    add_products_to_section,
    create_vendor_section,
    delete_vendor_section,
    fetch_section_product_ids,
    fetch_starter_suggestions,
    fetch_vendor_sections,
    remove_product_from_section,
    reorder_vendor_sections,
    replace_section_products,
    set_section_cover,
    update_vendor_section,
)
from app.controllers.vendor.campaigns import _serialize_vendor_voucher as serialize_vendor_voucher
from app.controllers.vendor.insights import fetch_vendor_insights, fetch_vendor_order_summary
from app.controllers.vendor.refunds import list_vendor_refunds
from app.controllers.vendor_controller import (
    acknowledge_vendor_order,
    archive_vendor_voucher,
    bulk_update_vendor_products,
    confirm_vendor_order_return,
    create_vendor_product,
    create_vendor_voucher,
    delete_vendor_product,
    fetch_my_vendor_application,
    fetch_vendor_analytics,
    fetch_vendor_dashboard,
    fetch_vendor_delivery_settings,
    fetch_vendor_order_tracking,
    fetch_vendor_profile,
    fetch_vendor_store,
    get_vendor_order,
    get_vendor_return_request,
    gift_vendor_voucher,
    hand_over_vendor_order,
    list_vendor_customers,
    list_vendor_inventory_feed,
    list_vendor_orders,
    list_vendor_product_inventory_movements,
    list_vendor_product_performance,
    list_vendor_products,
    list_vendor_return_requests,
    list_vendor_reviews,
    list_vendor_voucher_redemptions,
    list_vendor_vouchers,
    notify_vendor_order_departure,
    patch_vendor_product_stock,
    patch_vendor_return_request,
    reply_to_vendor_review,
    request_odos_courier,
    set_vendor_order_dispatch_photo,
    submit_vendor_application,
    update_vendor_delivery_settings,
    update_vendor_order_status,
    update_vendor_product,
    update_vendor_product_status,
    update_vendor_store,
    update_vendor_voucher,
    upload_vendor_business_certificate,
)
from app.controllers.vendor_fleet_controller import (
    create_vendor_rider_invite,
    list_vendor_riders,
    remove_vendor_rider,
    revoke_vendor_rider_invite,
)
from app.controllers.wallet_controller import (
    _serialize_vendor_withdrawal_request as serialize_withdrawal_request,
)
from app.controllers.wallet_controller import (
    create_vendor_withdrawal_request,
    fetch_vendor_wallet,
    list_vendor_payout_institutions,
    update_vendor_payout_details,
)
from app.core import idempotency
from app.core.auth import get_current_user
from app.core.database import get_db
from app.core.rate_limit import limit_voucher_gift
from app.helpers.request_models import validated
from app.models import User, VendorWithdrawalRequest, Voucher
from app.models.inventory import MAX_STOCK
from app.schemas.admin import AdminMerchandisingCampaignOptInRead
from app.schemas.catalog import (
    VendorCampaignBriefRead,
    VendorCampaignSubmissionPayload,
    VendorCampaignSubmissionResult,
    VendorCampaignWorkspaceRead,
)
from app.schemas.order import OrderCancellationRequest, VendorRefundRead
from app.schemas.tracking import TrackRead
from app.schemas.user import MessageResponse
from app.schemas.vendor import (
    ChangeRiderRequest,
    ChooseRiderRequest,
    RiderChoiceRead,
    RiderOptionsRead,
    VendorAnalyticsRead,
    VendorApplicationCategoryRead,
    VendorApplicationRead,
    VendorCustomerRead,
    VendorDashboardRead,
    VendorDeliverySettingsRead,
    VendorDeliverySettingsUpdate,
    VendorFlashSaleNominationCreate,
    VendorFlashSaleNominationRead,
    VendorHandoverCode,
    VendorInventoryFeedRead,
    VendorInventoryMovementRead,
    VendorOrderRead,
    VendorOrderStatusUpdate,
    VendorPayoutInstitutionRead,
    VendorProductBulkUpdate,
    VendorProductCreate,
    VendorProductPerformanceRead,
    VendorProductRead,
    VendorProductStatusUpdate,
    VendorProductStockUpdate,
    VendorProductUpdate,
    VendorProfileRead,
    VendorReturnRequestRead,
    VendorReturnRequestUpdate,
    VendorReviewRead,
    VendorReviewReplyUpdate,
    VendorRiderInviteCreate,
    VendorRiderInviteRead,
    VendorRidersRead,
    VendorStoreRead,
    VendorStoreSectionCreate,
    VendorStoreSectionProductsReplace,
    VendorStoreSectionProductsUpdate,
    VendorStoreSectionRead,
    VendorStoreSectionReorder,
    VendorStoreSectionSuggestions,
    VendorStoreSectionUpdate,
    VendorVoucherGiftPayload,
    VendorVoucherRead,
    VendorVoucherRedemptionRead,
    VendorVoucherUpsert,
    VendorWalletPayoutDetailsUpdate,
    VendorWalletRead,
    VendorWithdrawalCreate,
    VendorWithdrawalRequestRead,
)
from app.schemas.vendor_insights import VendorInsightsRead, VendorOrderSummaryRead
from app.services.finance_math import MAX_AMOUNT
from app.services.shop_rider_service import change_rider, choose_rider, rider_options
from app.services.vendor_category_service import list_application_categories

#: Whole-cedi ceiling on a price. Prices are integers and the payment row stores subunits in
#: a Postgres `integer`, so anything above this overflows at CHECKOUT rather than being
#: refused at entry -- a product priced 99,999,999 was accepted and then 500'd the order.
MAX_PRICE = int(MAX_AMOUNT)

router = APIRouter(prefix="/vendor", tags=["vendor"])


def _split_csv_values(value: str | None) -> list[str] | None:
    if not value:
        return None
    cleaned = [item.strip() for item in value.split(",") if item.strip()]
    return cleaned or None


def _split_multiline_values(value: str | None) -> list[str] | None:
    if not value:
        return None
    cleaned = [item.strip() for item in value.splitlines() if item.strip()]
    return cleaned or None


def _blank_to_none(value: str | None) -> str | None:
    """Pass a price through as text for the schema to parse; blank means absent."""
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _parse_optional_float(value: str | None) -> float | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        number = float(cleaned)
    except ValueError:
        number = float("nan")
    # float() also reads "nan" and "1e999", and one such shop pin broke every
    # sum over shops near it.
    if not math.isfinite(number):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="That map position isn't a number."
        )
    return number


@router.post(
    "/applications",
    response_model=VendorApplicationRead,
    status_code=status.HTTP_201_CREATED,
)
async def create_vendor_application(
    business_name: Annotated[str, Form(min_length=2, max_length=160)],
    business_description: Annotated[str, Form(min_length=20, max_length=1000)],
    phone_number: Annotated[str, Form(min_length=7, max_length=30)],
    region: Annotated[str, Form(min_length=2, max_length=120)],
    city: Annotated[str, Form(min_length=2, max_length=120)],
    store_name: Annotated[str, Form(min_length=2, max_length=160)],
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    whatsapp_number: Annotated[str | None, Form(max_length=30)] = None,
    #: Optional since the service intake shipped: the form does not ask a
    #: provider which shelf they belong on, and their primary trade stands in
    #: for it. Still required of anyone selling products -- enforced in the
    #: controller, where the business type is known. A client that always
    #: sends it, including the shipped mobile app, is unaffected.
    business_category: Annotated[str | None, Form(max_length=120)] = None,
    #: Comma-separated: "products", "services", or both. Optional and
    #: defaulting to products, so a client that predates the business-type
    #: step -- including the shipped mobile app -- keeps applying exactly as
    #: it does today.
    offerings: Annotated[str | None, Form(max_length=60)] = None,
    market_id: Annotated[str | None, Form(max_length=50)] = None,
    store_location: Annotated[str | None, Form(max_length=255)] = None,
    store_latitude: Annotated[str | None, Form(max_length=32)] = None,
    store_longitude: Annotated[str | None, Form(max_length=32)] = None,
    store_instagram_url: Annotated[str | None, Form(max_length=255)] = None,
    store_facebook_url: Annotated[str | None, Form(max_length=255)] = None,
    store_tiktok_url: Annotated[str | None, Form(max_length=255)] = None,
    store_twitter_url: Annotated[str | None, Form(max_length=255)] = None,
    store_whatsapp_url: Annotated[str | None, Form(max_length=255)] = None,
    store_website_url: Annotated[str | None, Form(max_length=255)] = None,
    store_description: Annotated[str | None, Form(max_length=1000)] = None,
    ghana_card_number: Annotated[str | None, Form(max_length=60)] = None,
    business_registration_number: Annotated[str | None, Form(max_length=120)] = None,
    #: Slugs from `service_categories`, comma-separated; the first is the
    #: primary trade. Required when the application offers services, and
    #: validated against the table -- never taken on trust from the form.
    service_category_ids: Annotated[str | None, Form(max_length=400)] = None,
    #: Newline-separated, not comma: areas and credentials are written by hand
    #: and routinely contain commas ("Accra, Greater Accra").
    service_areas: Annotated[str | None, Form(max_length=3000)] = None,
    qualifications: Annotated[str | None, Form(max_length=2200)] = None,
    #: Comma-separated subset of provider | customer | remote | agreed.
    service_location_modes: Annotated[str | None, Form(max_length=80)] = None,
    years_experience: Annotated[str | None, Form(max_length=12)] = None,
    #: Null means the question was not asked. False is a complete answer: a
    #: mobile trade has nowhere for a customer to visit.
    has_physical_premises: Annotated[bool | None, Form()] = None,
    logo_image: UploadFile | None = File(default=None),
    banner_image: UploadFile | None = File(default=None),
    shop_image: UploadFile | None = File(default=None),
    #: The business certificate, supplied at application time so a reviewer can
    #: check it before deciding rather than after. Optional: the backend treats
    #: an absent one as absent, and plenty of real traders are unregistered.
    business_certificate: UploadFile | None = File(default=None),
    #: Photographs of finished work -- a provider's shop front.
    portfolio_images: list[UploadFile] | None = File(default=None),
):
    return await submit_vendor_application(
        db,
        current_user,
        offerings=offerings,
        business_name=business_name,
        business_category=business_category,
        business_description=business_description,
        phone_number=phone_number,
        whatsapp_number=whatsapp_number,
        region=region,
        city=city,
        market_id=market_id,
        store_location=store_location,
        store_latitude=_parse_optional_float(store_latitude),
        store_longitude=_parse_optional_float(store_longitude),
        store_instagram_url=store_instagram_url,
        store_facebook_url=store_facebook_url,
        store_tiktok_url=store_tiktok_url,
        store_twitter_url=store_twitter_url,
        store_whatsapp_url=store_whatsapp_url,
        store_website_url=store_website_url,
        store_name=store_name,
        store_description=store_description,
        ghana_card_number=ghana_card_number,
        business_registration_number=business_registration_number,
        logo_image=logo_image,
        banner_image=banner_image,
        shop_image=shop_image,
        business_certificate=business_certificate,
        service_category_ids=service_category_ids,
        service_areas=service_areas,
        service_location_modes=service_location_modes,
        years_experience=years_experience,
        qualifications=qualifications,
        has_physical_premises=has_physical_premises,
        portfolio_images=portfolio_images,
    )


@router.get(
    "/applications/categories",
    response_model=list[VendorApplicationCategoryRead],
)
def get_vendor_application_categories(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """The categories the application form offers.

    Wider than `/catalog/categories`, which hides inactive rows from shoppers.
    Signed in rather than public, because which categories an admin has switched
    off is operational detail a shopper has no reason to see.
    """
    return list_application_categories(db)


@router.get("/applications/me", response_model=VendorApplicationRead | None)
def get_my_vendor_application(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return fetch_my_vendor_application(db, current_user)


@router.post("/store/certificate", response_model=VendorStoreRead)
async def post_vendor_business_certificate(
    current_user: Annotated[User, Depends(get_current_user)],
    certificate: Annotated[UploadFile, File()],
    db: Session = Depends(get_db),
):
    """Submit a business certificate for review.

    Puts the shop in the queue rather than granting the badge. The document is
    stored privately and only an admin can read it back.
    """
    return await upload_vendor_business_certificate(db, current_user, certificate)


@router.get("/me", response_model=VendorProfileRead | None)
def get_vendor_profile(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return fetch_vendor_profile(db, current_user)


@router.get("/dashboard", response_model=VendorDashboardRead)
def get_vendor_dashboard(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return fetch_vendor_dashboard(db, current_user)


@router.get("/analytics", response_model=VendorAnalyticsRead)
def get_vendor_analytics(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    period: Annotated[str, Query(max_length=10)] = "30d",
):
    return fetch_vendor_analytics(db, current_user, period=period)


@router.get("/analytics/insights", response_model=VendorInsightsRead)
def get_vendor_insights(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    period: Annotated[str, Query(max_length=10)] = "30d",
):
    return fetch_vendor_insights(db, current_user, period=period)


@router.get("/reviews", response_model=list[VendorReviewRead])
def get_vendor_reviews(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    q: Annotated[str | None, Query(max_length=160)] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
    offset: Annotated[int | None, Query(ge=0)] = None,
):
    return list_vendor_reviews(db, current_user, q=q, limit=limit, offset=offset)


@router.patch("/reviews/{review_id}/reply", response_model=VendorReviewRead)
def patch_vendor_review_reply(
    review_id: str,
    payload: VendorReviewReplyUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return reply_to_vendor_review(db, current_user, review_id, payload)


@router.get("/customers", response_model=list[VendorCustomerRead])
def get_vendor_customers(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    q: Annotated[str | None, Query(max_length=160)] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
    offset: Annotated[int | None, Query(ge=0)] = None,
):
    return list_vendor_customers(db, current_user, q=q, limit=limit, offset=offset)


@router.get("/refunds", response_model=list[VendorRefundRead])
def get_vendor_refunds(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Refunds on this vendor's orders, for their awareness.

    Read-only on purpose. A vendor is settled only when a package is delivered,
    so a cancelled paid order never reached them — ODOS is still holding that
    money and ODOS refunds it. There is nothing here for a vendor to pay back.

    They need to see it because only paid orders reach them. An order appears,
    then vanishes from their list when it is cancelled, and without this they
    are left wondering what happened to it.
    """
    return list_vendor_refunds(db, current_user)


@router.get("/returns", response_model=list[VendorReturnRequestRead])
def get_vendor_returns(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_vendor_return_requests(db, current_user)


@router.get("/returns/{return_request_id}", response_model=VendorReturnRequestRead)
def get_vendor_return_detail(
    return_request_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return get_vendor_return_request(db, current_user, return_request_id)


@router.patch("/returns/{return_request_id}", response_model=VendorReturnRequestRead)
def patch_vendor_return(
    return_request_id: str,
    payload: VendorReturnRequestUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return patch_vendor_return_request(db, current_user, return_request_id, payload)


@router.get("/wallet", response_model=VendorWalletRead)
def get_vendor_wallet(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return fetch_vendor_wallet(db, current_user)


@router.get("/wallet/payout-institutions", response_model=list[VendorPayoutInstitutionRead])
def get_vendor_wallet_payout_institutions(
    payout_method_type: str,
    current_user: Annotated[User, Depends(get_current_user)],
):
    return list_vendor_payout_institutions(current_user, payout_method_type)


@router.patch("/wallet/payout-details", response_model=VendorWalletRead)
def patch_vendor_wallet_payout_details(
    payload: VendorWalletPayoutDetailsUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return update_vendor_payout_details(db, current_user, payload)


@router.post(
    "/wallet/withdrawals",
    response_model=VendorWithdrawalRequestRead,
    status_code=status.HTTP_201_CREATED,
)
def post_vendor_wallet_withdrawal(
    payload: VendorWithdrawalCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    made = idempotency.create_once(
        db, VendorWithdrawalRequest, "vendor-withdrawal", current_user.id, idempotency_key,
        lambda: create_vendor_withdrawal_request(db, current_user, payload),
    )
    return serialize_withdrawal_request(db.get(VendorWithdrawalRequest, made.id))


@router.get("/products", response_model=list[VendorProductRead])
def get_vendor_products(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    q: Annotated[str | None, Query(max_length=160)] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
    offset: Annotated[int | None, Query(ge=0)] = None,
):
    return list_vendor_products(db, current_user, q=q, limit=limit, offset=offset)


# Declared ahead of any "/products/{product_id}" GET so the literal segment is
# matched first rather than being captured as a product id.
@router.get("/products/performance", response_model=list[VendorProductPerformanceRead])
def get_vendor_product_performance(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    days: Annotated[int, Query(ge=1, le=365)] = 30,
):
    return list_vendor_product_performance(db, current_user, days=days)



@router.post("/products", response_model=VendorProductRead, status_code=status.HTTP_201_CREATED)
async def add_vendor_product(
    name: Annotated[str, Form(min_length=1, max_length=255)],
    description: Annotated[str, Form(min_length=1, max_length=1000)],
    category: Annotated[str, Form(min_length=1, max_length=120)],
    # Text, parsed by the schema with Decimal so 150.50 stays 150.50 (D9).
    price: Annotated[str, Form(min_length=1, max_length=20)],
    stock: Annotated[int, Form(ge=0, le=MAX_STOCK)],
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    old_price: Annotated[str | None, Form()] = None,
    category_slug: Annotated[str | None, Form(max_length=120)] = None,
    subcategory: Annotated[str | None, Form(max_length=120)] = None,
    image_key: Annotated[str, Form(min_length=1, max_length=100)] = "bag",
    image_url: Annotated[str | None, Form(max_length=500)] = None,
    placement_tags: Annotated[str | None, Form(max_length=255)] = None,
    color_options: Annotated[str | None, Form(max_length=255)] = None,
    size_options: Annotated[str | None, Form(max_length=255)] = None,
    specifications: Annotated[str | None, Form(max_length=3000)] = None,
    package_size: Annotated[str, Form(max_length=8)] = "small",
    is_returnable: Annotated[bool, Form()] = True,
    is_negotiable: Annotated[bool, Form()] = False,
    min_acceptable_price: Annotated[str | None, Form()] = None,
    negotiation_max_quantity: Annotated[str | None, Form()] = None,
    negotiation_note: Annotated[str | None, Form(max_length=255)] = None,
    images: list[UploadFile] | None = File(default=None),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    # A retried create returns the product the first attempt made (A5-R6).
    # Kept apart from `current_user`, which can't be read once a save has failed.
    seller_id = current_user.id
    earlier = idempotency.claim("vendor-product", seller_id, idempotency_key)
    if earlier:
        from app.controllers.vendor_controller import serialize_vendor_product
        from app.models import Product

        product = db.get(Product, earlier)
        if product is not None and product.vendor_user_id == current_user.id:
            return serialize_vendor_product(product)
    payload = validated(
        VendorProductCreate,
        name=name,
        description=description,
        category=category,
        category_slug=category_slug,
        subcategory=subcategory,
        price=price,
        old_price=_blank_to_none(old_price),
        stock=stock,
        image_key=image_key,
        image_url=image_url,
        placement_tags=_split_csv_values(placement_tags),
        color_options=_split_csv_values(color_options),
        size_options=_split_csv_values(size_options),
        specifications=_split_multiline_values(specifications),
        package_size=package_size,
        is_returnable=is_returnable,
        is_negotiable=is_negotiable,
        min_acceptable_price=_blank_to_none(min_acceptable_price),
        negotiation_max_quantity=_blank_to_none(negotiation_max_quantity),
        negotiation_note=negotiation_note,
    )
    try:
        created = await create_vendor_product(db, current_user, payload, images)
    except Exception:
        idempotency.release("vendor-product", seller_id, idempotency_key)
        raise
    idempotency.remember("vendor-product", seller_id, idempotency_key, created.id)
    return created


@router.patch("/products/bulk", response_model=list[VendorProductRead])
def patch_vendor_products_bulk(
    payload: VendorProductBulkUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return bulk_update_vendor_products(
        db,
        current_user,
        product_ids=payload.product_ids,
        stock=payload.stock,
        next_status=payload.status,
    )


@router.patch("/products/{product_id}", response_model=VendorProductRead)
async def patch_vendor_product(
    product_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    name: Annotated[str | None, Form(min_length=1, max_length=255)] = None,
    description: Annotated[str | None, Form(min_length=1, max_length=1000)] = None,
    category: Annotated[str | None, Form(min_length=1, max_length=120)] = None,
    category_slug: Annotated[str | None, Form(max_length=120)] = None,
    subcategory: Annotated[str | None, Form(max_length=120)] = None,
    price: Annotated[str | None, Form(max_length=20)] = None,
    old_price: Annotated[str | None, Form()] = None,
    stock: Annotated[int | None, Form(ge=0, le=MAX_STOCK)] = None,
    #: The count the seller was looking at when they changed it.
    stock_was: Annotated[int | None, Form(ge=0)] = None,
    image_key: Annotated[str | None, Form(min_length=1, max_length=100)] = None,
    image_url: Annotated[str | None, Form(max_length=500)] = None,
    image_urls: Annotated[str | None, Form(max_length=4000)] = None,
    placement_tags: Annotated[str | None, Form(max_length=255)] = None,
    color_options: Annotated[str | None, Form(max_length=255)] = None,
    size_options: Annotated[str | None, Form(max_length=255)] = None,
    specifications: Annotated[str | None, Form(max_length=3000)] = None,
    package_size: Annotated[str | None, Form(max_length=8)] = None,
    is_returnable: Annotated[bool | None, Form()] = None,
    is_negotiable: Annotated[bool | None, Form()] = None,
    min_acceptable_price: Annotated[str | None, Form()] = None,
    negotiation_max_quantity: Annotated[str | None, Form()] = None,
    negotiation_note: Annotated[str | None, Form(max_length=255)] = None,
    status_value: Annotated[str | None, Form(alias="status", max_length=30)] = None,
    #: Fields to empty, by name and separated by commas, such as "color_options,size_options".
    clear: Annotated[str | None, Form(max_length=255)] = None,
    images: list[UploadFile] | None = File(default=None),
):
    # Only the fields the client actually sent.
    #
    # This is a PATCH, and the controller relies on `model_dump(exclude_unset=True)` to apply
    # just what changed. Passing every parameter here defeats that: an absent multipart field
    # arrives as None, Pydantic records it as explicitly SET to None, and the controller
    # faithfully writes NULL.
    #
    # The consequence was data loss on an everyday action. Editing only the price cleared
    # `image_url`, so the product lost its main photograph and fell back to placeholder
    # artwork on the storefront — with a 200 and no warning. Measured: price 249 -> 255 and
    # image_url -> NULL in the same request.
    #
    # None means "absent", which is the only thing this filter decides. An empty string still
    # gets through, and the SCHEMA normalises it to None — so "not mentioned" and "mentioned as
    # empty" stay distinguishable here even though both end up null downstream.
    #
    # A blank never empties a column, so an app that sends one for something it did not load
    # does no harm. Emptying is asked for by name, in `clear`.
    fields = {
        "name": name,
        "description": description,
        "category": category,
        "category_slug": category_slug,
        "subcategory": subcategory,
        "price": price,
        "old_price": _blank_to_none(old_price),
        "stock": stock,
        "image_key": image_key,
        "image_url": image_url,
        "image_urls": _split_multiline_values(image_urls),
        "placement_tags": _split_csv_values(placement_tags),
        "color_options": _split_csv_values(color_options),
        "size_options": _split_csv_values(size_options),
        "specifications": _split_multiline_values(specifications),
        "package_size": package_size,
        "is_returnable": is_returnable,
        "is_negotiable": is_negotiable,
        "min_acceptable_price": _blank_to_none(min_acceptable_price),
        "negotiation_max_quantity": _blank_to_none(negotiation_max_quantity),
        "negotiation_note": negotiation_note,
        "status": status_value,
    }
    payload = validated(
        VendorProductUpdate,
        **{key: value for key, value in fields.items() if value is not None},
    )
    return await update_vendor_product(
        db, current_user, product_id, payload, images, clear=_split_csv_values(clear) or (), stock_was=stock_was
    )


@router.delete("/products/{product_id}", response_model=MessageResponse)
def remove_vendor_product(
    product_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    delete_vendor_product(db, current_user, product_id)
    return MessageResponse(message="Product removed successfully.")


@router.patch("/products/{product_id}/status", response_model=VendorProductRead)
def patch_vendor_product_status(
    product_id: str,
    payload: VendorProductStatusUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return update_vendor_product_status(db, current_user, product_id, payload.status)


@router.patch("/products/{product_id}/stock", response_model=VendorProductRead)
def patch_vendor_product_stock_route(
    product_id: str,
    payload: VendorProductStockUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return patch_vendor_product_stock(
        db, current_user, product_id, payload.stock, stock_was=payload.stock_was
    )


@router.get(
    "/products/{product_id}/inventory-movements",
    response_model=list[VendorInventoryMovementRead],
)
def get_vendor_product_inventory_movements(
    product_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    limit: Annotated[int | None, Query(ge=1, le=100)] = 30,
    offset: Annotated[int | None, Query(ge=0)] = 0,
):
    return list_vendor_product_inventory_movements(
        db,
        current_user,
        product_id,
        limit=limit,
        offset=offset,
    )


@router.get("/inventory-movements", response_model=list[VendorInventoryFeedRead])
def get_vendor_inventory_feed(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    limit: Annotated[int | None, Query(ge=1, le=100)] = 40,
    offset: Annotated[int | None, Query(ge=0)] = 0,
):
    return list_vendor_inventory_feed(db, current_user, limit=limit, offset=offset)


@router.get("/orders", response_model=list[VendorOrderRead])
def get_vendor_orders(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    q: Annotated[str | None, Query(max_length=160)] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
    offset: Annotated[int | None, Query(ge=0)] = None,
    queue: Annotated[Literal["new", "active", "done"] | None, Query()] = None,
):
    return list_vendor_orders(db, current_user, q=q, limit=limit, offset=offset, queue=queue)


# Literal path, so it is declared ahead of "/orders/{order_id}".
@router.get("/orders/summary", response_model=VendorOrderSummaryRead)
def get_vendor_order_summary(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return fetch_vendor_order_summary(db, current_user)


@router.get("/orders/{order_id}", response_model=VendorOrderRead)
def get_vendor_order_detail(
    order_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return get_vendor_order(db, current_user, order_id)


@router.post("/orders/{order_id}/acknowledge", response_model=VendorOrderRead)
def post_vendor_order_acknowledge(
    order_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return acknowledge_vendor_order(db, current_user, order_id)


@router.get("/vouchers", response_model=list[VendorVoucherRead])
def get_vendor_vouchers(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_vendor_vouchers(db, current_user)


@router.post("/vouchers", response_model=VendorVoucherRead, status_code=status.HTTP_201_CREATED)
def post_vendor_voucher(
    payload: VendorVoucherUpsert,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    made = idempotency.create_once(
        db, Voucher, "vendor-voucher", current_user.id, idempotency_key,
        lambda: create_vendor_voucher(db, current_user, payload),
    )
    return serialize_vendor_voucher(db.get(Voucher, made.id))


@router.patch("/vouchers/{voucher_id}", response_model=VendorVoucherRead)
def patch_vendor_voucher(
    voucher_id: str,
    payload: VendorVoucherUpsert,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return update_vendor_voucher(db, current_user, voucher_id, payload)


@router.post("/vouchers/{voucher_id}/gift", response_model=VendorVoucherRead)
def post_vendor_voucher_gift(
    voucher_id: str,
    payload: VendorVoucherGiftPayload,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    limit_voucher_gift(current_user)
    return gift_vendor_voucher(db, current_user, voucher_id, payload)


@router.delete("/vouchers/{voucher_id}", response_model=MessageResponse)
def delete_vendor_voucher(
    voucher_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    archive_vendor_voucher(db, current_user, voucher_id)
    return MessageResponse(message="Store promotion archived successfully.")


@router.get(
    "/vouchers/{voucher_id}/redemptions",
    response_model=list[VendorVoucherRedemptionRead],
)
def get_vendor_voucher_redemptions(
    voucher_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_vendor_voucher_redemptions(db, current_user, voucher_id)


@router.get("/flash-sale-nominations", response_model=list[VendorFlashSaleNominationRead])
def get_vendor_flash_sale_nominations(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_vendor_flash_sale_nominations(db, current_user)


@router.post(
    "/flash-sale-nominations",
    response_model=VendorFlashSaleNominationRead,
    status_code=status.HTTP_201_CREATED,
)
def post_vendor_flash_sale_nomination(
    payload: VendorFlashSaleNominationCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return create_vendor_flash_sale_nomination(db, current_user, payload)


class VendorCampaignOptInCreate(BaseModel):
    campaign_id: UUID
    product_id: str = Field(min_length=1, max_length=100)


@router.get("/merchandising-campaigns/open", response_model=list[VendorCampaignBriefRead])
def get_vendor_open_merchandising_campaigns(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_vendor_open_campaigns(db, current_user)


@router.get(
    "/merchandising-campaign-opt-ins",
    response_model=list[AdminMerchandisingCampaignOptInRead],
)
def get_vendor_merchandising_campaign_opt_ins(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return list_vendor_campaign_opt_ins(db, current_user)


@router.post(
    "/merchandising-campaign-opt-ins",
    response_model=AdminMerchandisingCampaignOptInRead,
    status_code=status.HTTP_201_CREATED,
)
def post_vendor_merchandising_campaign_opt_in(
    payload: VendorCampaignOptInCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return create_vendor_campaign_opt_in(
        db,
        current_user,
        campaign_id=payload.campaign_id,
        product_id=payload.product_id,
    )


@router.get(
    "/merchandising-campaigns/{slug}/workspace",
    response_model=VendorCampaignWorkspaceRead,
)
def get_vendor_campaign_workspace(
    slug: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """The campaign brief plus this vendor's own submissions to it.

    Scoped to the authenticated caller — the route takes no vendor identifier, so there is
    nothing a browser could change to read another store's nominations.
    """
    return get_vendor_campaign_brief(db, current_user, slug)


@router.post(
    "/merchandising-campaigns/{slug}/submissions",
    response_model=VendorCampaignSubmissionResult,
    status_code=status.HTTP_201_CREATED,
)
def post_vendor_campaign_submissions(
    slug: str,
    payload: VendorCampaignSubmissionPayload,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Nominate several products at once. Each item succeeds or fails on its own."""
    return submit_vendor_campaign_products(db, current_user, slug, payload.items)


@router.patch("/orders/{order_id}/status", response_model=VendorOrderRead)
def patch_vendor_order_status(
    order_id: str,
    payload: VendorOrderStatusUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return update_vendor_order_status(db, current_user, order_id, payload)


@router.post("/orders/{order_id}/cancel", response_model=VendorOrderRead)
def post_vendor_order_cancel(
    order_id: str,
    payload: OrderCancellationRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Withdraw this vendor's own package from an order, with a reason.

    Only this shop's items are withdrawn — one shop running out of stock is not
    a reason to unwind a basket three shops could otherwise fill. Stock goes
    back and, if the shopper had paid, a refund is opened for exactly these
    lines plus this package's delivery.

    Prefer this over `PATCH /vendor/orders/{id}/status` with `cancelled`: that
    route carries no reason code, and the reason is what the shopper is told.
    """
    cancel_vendor_package(
        db,
        current_user,
        order_id,
        current_user.id,
        reason_code=payload.reason_code,
        note=payload.note,
        actor_role="vendor",
    )
    return get_vendor_order(db, current_user, order_id)


@router.post("/orders/{order_id}/dispatch-photo", response_model=VendorOrderRead)
async def post_vendor_order_dispatch_photo(
    order_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    photo: UploadFile = File(...),
):
    return await set_vendor_order_dispatch_photo(db, current_user, order_id, photo)


@router.post("/orders/{order_id}/notify-departure", response_model=VendorOrderRead)
def post_vendor_order_notify_departure(
    order_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return notify_vendor_order_departure(db, current_user, order_id)


@router.get("/orders/{order_id}/tracking", response_model=TrackRead | None)
def get_vendor_order_tracking(
    order_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Where this shop's package is, live while a rider has it; null when no
    ODOS delivery exists for it."""
    return fetch_vendor_order_tracking(db, current_user, order_id)


@router.post("/orders/{order_id}/confirm-return", response_model=VendorOrderRead)
def post_vendor_confirm_return(
    order_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """The rider brought this order's package back and the shop has it."""
    return confirm_vendor_order_return(db, current_user, order_id)


@router.post("/orders/{order_id}/request-courier")
def post_vendor_request_courier(
    order_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Ask ODOS to deliver this order with one of its riders.

    Opt-in per order. An order the vendor never asks about keeps the existing
    behaviour exactly: they dispatch it to their own rider themselves.
    """
    return request_odos_courier(db, current_user, order_id)


@router.post("/orders/{order_id}/handover", response_model=VendorOrderRead)
def post_vendor_order_handover(
    order_id: UUID,
    payload: VendorHandoverCode,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Type the customer's code: the order is delivered and the shop is paid."""
    return hand_over_vendor_order(db, current_user, order_id, payload.code)


@router.get("/orders/{order_id}/riders", response_model=RiderOptionsRead)
def get_vendor_order_riders(
    order_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Riders who could carry this order: the shop's own, and ODOS riders nearby."""
    return rider_options(db, current_user, order_id)


@router.post("/orders/{order_id}/rider", response_model=RiderChoiceRead)
def post_vendor_order_rider(
    order_id: UUID,
    payload: ChooseRiderRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Give the order to one of the shop's own riders, or ask one ODOS rider first."""
    return choose_rider(db, current_user, order_id, payload.courier_id)


@router.post("/orders/{order_id}/change-rider", response_model=RiderChoiceRead)
def post_vendor_order_change_rider(
    order_id: UUID,
    payload: ChangeRiderRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Take the order off a rider who hasn't collected it, and find another."""
    return change_rider(db, current_user, order_id, payload.reason)


@router.get("/delivery-settings", response_model=VendorDeliverySettingsRead)
def get_vendor_delivery_settings(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """What this shop charges to deliver, alongside the platform defaults it
    falls back to."""
    return fetch_vendor_delivery_settings(db, current_user)


@router.patch("/delivery-settings", response_model=VendorDeliverySettingsRead)
def patch_vendor_delivery_settings(
    payload: VendorDeliverySettingsUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Set this shop's own delivery prices.

    Only fields present in the body change; send null to clear an override and
    go back to the ODOS default. New prices apply to future orders only.
    """
    return update_vendor_delivery_settings(db, current_user, payload)


@router.get("/riders", response_model=VendorRidersRead)
def get_vendor_riders(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """This shop's own riders on the ODOS Rider app, and its pending invites."""
    return list_vendor_riders(db, current_user)


@router.post(
    "/riders/invites",
    response_model=VendorRiderInviteRead,
    status_code=status.HTTP_201_CREATED,
)
def post_vendor_rider_invite(
    payload: VendorRiderInviteCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Invite a rider by phone. When they apply in the ODOS Rider app with this
    (verified) number they join this shop's fleet without waiting for review."""
    return create_vendor_rider_invite(db, current_user, payload)


@router.delete("/riders/invites/{invite_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_vendor_rider_invite(
    invite_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    revoke_vendor_rider_invite(db, current_user, invite_id)


@router.post("/riders/{courier_id}/remove", status_code=status.HTTP_204_NO_CONTENT)
def post_vendor_rider_remove(
    courier_id: UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Stop a rider carrying this shop's deliveries. They are suspended, not
    moved into ODOS's own pool."""
    remove_vendor_rider(db, current_user, courier_id)


@router.get("/store", response_model=VendorStoreRead)
def get_vendor_store_profile(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return fetch_vendor_store(db, current_user)


@router.patch("/store", response_model=VendorStoreRead)
async def patch_vendor_store(
    name: Annotated[str, Form(min_length=2, max_length=160)],
    description: Annotated[str, Form(min_length=12, max_length=255)],
    category: Annotated[str, Form(min_length=2, max_length=120)],
    region: Annotated[str, Form(min_length=2, max_length=120)],
    city: Annotated[str, Form(min_length=2, max_length=120)],
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    market_id: Annotated[str | None, Form(max_length=50)] = None,
    audience_slugs: Annotated[str | None, Form(max_length=255)] = None,
    location: Annotated[str | None, Form(max_length=255)] = None,
    phone: Annotated[str | None, Form(max_length=30)] = None,
    contact_public: Annotated[bool | None, Form()] = None,
    email: Annotated[str | None, Form(max_length=255)] = None,
    latitude: Annotated[str | None, Form(max_length=32)] = None,
    longitude: Annotated[str | None, Form(max_length=32)] = None,
    instagram_url: Annotated[str | None, Form(max_length=255)] = None,
    facebook_url: Annotated[str | None, Form(max_length=255)] = None,
    tiktok_url: Annotated[str | None, Form(max_length=255)] = None,
    twitter_url: Annotated[str | None, Form(max_length=255)] = None,
    whatsapp_url: Annotated[str | None, Form(max_length=255)] = None,
    website_url: Annotated[str | None, Form(max_length=255)] = None,
    is_on_vacation: Annotated[bool | None, Form()] = None,
    vacation_message: Annotated[str | None, Form(max_length=500)] = None,
    business_hours: Annotated[str | None, Form(max_length=4000)] = None,
    logo_image: UploadFile | None = File(default=None),
    banner_image: UploadFile | None = File(default=None),
):
    business_hours_provided = business_hours is not None
    parsed_business_hours: dict | None = None
    if business_hours_provided:
        cleaned_business_hours = business_hours.strip()
        if cleaned_business_hours:
            try:
                parsed_business_hours = json.loads(cleaned_business_hours)
            except json.JSONDecodeError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="business_hours must be valid JSON.",
                ) from exc
            if not isinstance(parsed_business_hours, dict):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="business_hours must be the days of the week and their times.",
                )

    return await update_vendor_store(
        db,
        current_user,
        name=name,
        description=description,
        category=category,
        audience_slugs=_split_csv_values(audience_slugs),
        market_id=market_id,
        location=location,
        phone=phone,
        latitude=_parse_optional_float(latitude),
        longitude=_parse_optional_float(longitude),
        instagram_url=instagram_url,
        facebook_url=facebook_url,
        tiktok_url=tiktok_url,
        twitter_url=twitter_url,
        whatsapp_url=whatsapp_url,
        website_url=website_url,
        region=region,
        city=city,
        is_on_vacation=is_on_vacation,
        vacation_message=vacation_message,
        business_hours=parsed_business_hours,
        business_hours_provided=business_hours_provided,
        contact_public=contact_public,
        email=email,
        logo_image=logo_image,
        banner_image=banner_image,
    )


@router.get("/store/sections", response_model=list[VendorStoreSectionRead])
def get_store_sections(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return fetch_vendor_sections(db, current_user)


@router.get("/store/sections/starter-suggestions", response_model=VendorStoreSectionSuggestions)
def get_store_section_suggestions(
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Shelves to offer a vendor whose sections screen is empty."""
    return fetch_starter_suggestions(db, current_user)


@router.post(
    "/store/sections",
    response_model=VendorStoreSectionRead,
    status_code=status.HTTP_201_CREATED,
)
def post_store_section(
    payload: VendorStoreSectionCreate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return create_vendor_section(db, current_user, payload)


@router.post("/store/sections/reorder", response_model=list[VendorStoreSectionRead])
def post_store_sections_reorder(
    payload: VendorStoreSectionReorder,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return reorder_vendor_sections(db, current_user, payload)


@router.patch("/store/sections/{section_id}", response_model=VendorStoreSectionRead)
def patch_store_section(
    section_id: uuid.UUID,
    payload: VendorStoreSectionUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return update_vendor_section(db, current_user, section_id, payload)


@router.delete("/store/sections/{section_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_store_section(
    section_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    delete_vendor_section(db, current_user, section_id)


@router.get("/store/sections/{section_id}/products", response_model=list[str])
def get_store_section_products(
    section_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Product ids on this shelf, so the picker can show them already ticked."""
    return fetch_section_product_ids(db, current_user, section_id)


@router.post("/store/sections/{section_id}/products", response_model=VendorStoreSectionRead)
def post_store_section_products(
    section_id: uuid.UUID,
    payload: VendorStoreSectionProductsUpdate,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return add_products_to_section(db, current_user, section_id, payload)


@router.put("/store/sections/{section_id}/products", response_model=VendorStoreSectionRead)
def put_store_section_products(
    section_id: uuid.UUID,
    payload: VendorStoreSectionProductsReplace,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    """Set the shelf to exactly these products. An empty list clears it."""
    return replace_section_products(db, current_user, section_id, payload)


@router.post("/store/sections/{section_id}/cover", response_model=VendorStoreSectionRead)
async def post_store_section_cover(
    section_id: uuid.UUID,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
    cover_image: UploadFile = File(...),
):
    return await set_section_cover(db, current_user, section_id, cover_image)


@router.delete(
    "/store/sections/{section_id}/products/{product_id}",
    response_model=VendorStoreSectionRead,
)
def delete_store_section_product(
    section_id: uuid.UUID,
    product_id: str,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Session = Depends(get_db),
):
    return remove_product_from_section(db, current_user, section_id, product_id)
